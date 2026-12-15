"""Offline contract for Draft Room's selected-client provider authorization."""

from types import SimpleNamespace

import pytest

from app.services import draft_pipeline, llm_client
from app.services.draft_provider_policy import ProviderPolicyError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "instant_configured", "selected", "sensitive"),
    [
        ("thinking", True, "thinking", False),
        ("editorial", True, "editorial", True),
        ("instant", True, "instant", False),
        ("instant", False, "thinking", True),
    ],
)
@pytest.mark.parametrize("allowed", [True, False], ids=["allowed", "denied"])
async def test_production_call_authorizes_selected_client(
    monkeypatch, mode, instant_configured, selected, sensitive, allowed
):
    events = []

    class StubClient:
        def __init__(self, lane):
            events.append(("create", lane))
            self.base_url = f"https://{lane}.example.test/v1"
            self._client = SimpleNamespace(follow_redirects=False)

        async def start(self):
            events.append(("start",))

        async def chat_completion_stream(self, messages, **kwargs):
            events.append(("stream",))
            yield "example response"

        async def close(self):
            events.append(("close",))

    def authorize(url, *, sensitive):
        events.append(("authorize", url, sensitive))
        if not allowed:
            raise ProviderPolicyError(
                "policy denied the test client",
                code="provider_origin_not_allowed",
            )

    monkeypatch.setattr(llm_client, "create_thinking_client", lambda: StubClient("thinking"))
    monkeypatch.setattr(llm_client, "create_editorial_client", lambda: StubClient("editorial"))
    monkeypatch.setattr(llm_client, "create_instant_client", lambda: StubClient("instant"))
    monkeypatch.setattr(llm_client, "instant_endpoint_configured", lambda _: instant_configured)
    monkeypatch.setattr(draft_pipeline, "assert_provider_allowed", authorize)

    call = draft_pipeline.default_deps().complete(
        "example prompt", logical_mode=mode, temperature=0, sensitive=sensitive
    )
    expected = [
        ("create", selected),
        ("authorize", f"https://{selected}.example.test/v1", sensitive),
    ]
    if allowed:
        assert (await call).text == "example response"
        expected.extend([("start",), ("stream",)])
    else:
        with pytest.raises(ProviderPolicyError) as rejection:
            await call
        assert rejection.value.code == "provider_origin_not_allowed"

    assert events == [*expected, ("close",)]
