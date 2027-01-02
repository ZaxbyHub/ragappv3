"""The embedded inference boundary only exposes configured, granted chat."""

import asyncio
import json
import struct
from contextlib import asynccontextmanager

import pytest

from app import general_inference as inference


@pytest.fixture(autouse=True)
def isolated_admission(monkeypatch):
    from app.services import admission

    monkeypatch.setattr(admission, "_controller", None)


@pytest.mark.parametrize("model", ["Thinking", "Instant"])
def test_rechecks_grant_after_waiting_for_shared_capacity(monkeypatch, model):
    state = {"valid": True}
    seen = []

    class Controller:
        @asynccontextmanager
        async def admit(self, lane):
            seen.append(lane)
            state["valid"] = False
            yield

    monkeypatch.setattr(inference, "get_admission_controller", Controller)
    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: [model])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "") if state["valid"] else None)
    assert asyncio.run(invoke(request(model=model))) == [{"error": "unauthorized"}]
    assert seen == [inference.AdmissionClass.INSTANT if model == "Instant" else inference.AdmissionClass.CHAT]


class Writer:
    def __init__(self):
        self.frames = []

    def write(self, data):
        self.frames.append(json.loads(data))

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


def request(op="answer", model="Thinking"):
    return {"op": op, "digest": "ab" * 32, "model": model,
            "messages": [{"role": "user", "content": "hello"}]}


@pytest.mark.parametrize("peer", ["foreign", "missing", "error"])
def test_private_sockets_reject_unverified_linux_peers(monkeypatch, peer):
    from app.general_access import _donsetch_config

    monkeypatch.setattr(inference.socket, "SO_PEERCRED", 17, raising=False)
    monkeypatch.setattr(inference.os, "getuid", lambda: 1000, raising=False)

    class PeerSocket:
        def getsockopt(self, level, option, size):
            assert (level, option, size) == (inference.socket.SOL_SOCKET, 17, 12)
            if peer == "error":
                raise OSError("peer credentials unavailable")
            return struct.pack("3i", 42, 1001, 1001)

    class UnverifiedWriter(Writer):
        def get_extra_info(self, name):
            assert name == "socket"
            return None if peer == "missing" else PeerSocket()

        def close(self):
            self.closed = True

    class UnreadableRequest:
        async def readline(self):
            pytest.fail("Unverified peers must be denied before request parsing")

    async def check():
        for handler in (inference.handle_inference, _donsetch_config):
            writer = UnverifiedWriter()
            assert not inference._peer_allowed(writer)
            await handler(UnreadableRequest(), writer)
            assert writer.closed and writer.frames == []

    asyncio.run(check())


async def invoke(payload):
    reader = asyncio.StreamReader()
    reader.feed_data(json.dumps(payload).encode() + b"\n")
    writer = Writer()
    await inference.handle_inference(reader, writer)
    return writer.frames


@pytest.mark.parametrize("payload", [
    {**request(), "extra": True},
    {**request(op="claims"), "response_format": {"type": "json_schema"}},
    {**request(), "digest": "AB" * 32},
    {**request(), "messages": [{"role": "tool", "content": "secret"}]},
    {**request(), "messages": [{"role": "user", "content": "x"}] * 129},
])
def test_strict_request(payload):
    with pytest.raises(ValueError):
        inference._parse(json.dumps(payload).encode() + b"\n")


def test_models_order_and_removed_alias(monkeypatch):
    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "thinking_endpoint_configured", lambda: False)
    monkeypatch.setattr(inference, "instant_endpoint_configured", lambda: True)
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    assert asyncio.run(invoke({"op": "models"})) == [{"models": ["Instant"]}]
    assert asyncio.run(invoke(request())) == [{"error": "unavailable"}]


@pytest.mark.parametrize("configured, expected", [(100, 100), (4096, 4096), (32768, 8192)])
def test_answer_filters_reasoning_and_clamps_budget(monkeypatch, configured, expected):
    seen = {}

    class Client:
        max_tokens = configured

        async def start(self):
            pass

        async def close(self):
            seen["closed"] = True

        async def chat_completion_stream(self, messages, **kwargs):
            seen.update(kwargs)
            yield object()
            yield "visible"

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    assert asyncio.run(invoke(request())) == [{"text": "visible"}, {"done": True}]
    assert seen == {"max_tokens": expected, "temperature": 0.2, "closed": True}


@pytest.mark.parametrize("reason,content,expected", [
    ("length", "partial", [{"text": "partial"}, {"finish_reason": "length"}]),
    ("length", "", [{"error": "unavailable"}]),
    ("content_filter", "partial", [{"text": "partial"}, {"error": "unavailable"}]),
    ("tool_calls", "partial", [{"text": "partial"}, {"error": "unavailable"}]),
])
def test_answer_terminal_frames(monkeypatch, reason, content, expected):
    class Client:
        last_metrics = {"finish_reason": reason}

        async def start(self):
            pass

        async def close(self):
            pass

        async def chat_completion_stream(self, messages, **kwargs):
            if content:
                yield content

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    assert asyncio.run(invoke(request())) == expected


@pytest.mark.parametrize("configured, expected", [(100, 100), (32768, 8192)])
@pytest.mark.parametrize(
    "op, expected_format",
    [
        ("claims", inference.CLAIMS_FORMAT),
        ("public_claims", inference.PUBLIC_CLAIMS_FORMAT),
    ],
)
def test_claims_uses_fixed_response_format_and_answer_budget(
    monkeypatch, configured, expected, op, expected_format
):
    seen = {}

    class Client:
        max_tokens = configured

        async def start(self):
            pass

        async def close(self):
            seen["closed"] = True

        async def chat_completion_stream(self, messages, **kwargs):
            seen.update(kwargs)
            yield '{"claims":[]}'

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    monkeypatch.setattr(inference, "create_thinking_client", Client)

    assert asyncio.run(invoke(request(op=op))) == [
        {"text": '{"claims":[]}'},
        {"done": True},
    ]
    assert seen == {
        "max_tokens": expected,
        "temperature": 0.2,
        "response_format": expected_format,
        "closed": True,
    }


def test_public_claims_requires_a_source_id():
    source_ids = (
        inference.PUBLIC_CLAIMS_FORMAT["json_schema"]["schema"]["properties"]["claims"]["items"][
            "properties"
        ]["source_ids"]
    )

    assert source_ids["minItems"] == 1


def test_claims_provider_error_does_not_retry_as_answer(monkeypatch):
    calls = []

    class Client:
        async def start(self):
            pass

        async def close(self):
            pass

        async def chat_completion_stream(self, messages, **kwargs):
            calls.append(kwargs)
            raise RuntimeError("provider rejected structured output")
            yield "unreachable"

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    monkeypatch.setattr(inference, "create_thinking_client", Client)

    assert asyncio.run(invoke(request(op="claims"))) == [{"error": "unavailable"}]
    assert len(calls) == 1
    assert calls[0]["response_format"] is inference.CLAIMS_FORMAT


def test_provider_permission_failure_does_not_revoke_chat(monkeypatch):
    def denied():
        raise PermissionError("provider access failed")

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    monkeypatch.setattr(inference, "create_thinking_client", denied)
    assert asyncio.run(invoke(request())) == [{"error": "unavailable"}]


def test_revocation_survives_failed_provider_cleanup(monkeypatch):
    state = {"valid": True}

    class Client:
        async def start(self):
            pass

        async def chat_completion_stream(self, messages, **kwargs):
            yield "first"
            state["valid"] = False
            yield "discarded"

        async def close(self):
            raise RuntimeError("provider cleanup failed")

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "") if state["valid"] else None)
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    assert asyncio.run(invoke(request())) == [{"text": "first"}, {"error": "unauthorized"}]


def test_revocation_cancels_waiting_stream(monkeypatch):
    state = {"valid": True, "closed": False}

    class Client:
        max_tokens = None

        async def start(self):
            pass

        async def close(self):
            state["closed"] = True

        async def chat_completion_stream(self, messages, **kwargs):
            yield "first"
            state["valid"] = False
            await asyncio.Event().wait()

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint") if state["valid"] else None)
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    assert asyncio.run(invoke(request())) == [{"text": "first"}, {"error": "unauthorized"}]
    assert state["closed"]


def test_invalid_grant_never_constructs_client(monkeypatch):
    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "resolve_grant", lambda _: None)
    assert asyncio.run(invoke(request())) == [{"error": "unauthorized"}]


def test_planner_uses_no_think_and_caps_tokens(monkeypatch):
    seen = {}

    class Client:
        max_tokens = 100

        async def start(self):
            pass

        async def close(self):
            pass

        async def chat_completion(self, messages, **kwargs):
            kwargs.pop("metrics_sink")
            seen.update(kwargs)
            return "plan"

    monkeypatch.delenv("GENERAL_CHAT_PLANNER_ENABLE_THINKING", raising=False)
    monkeypatch.delenv("GENERAL_CHAT_PLANNER_REASONING_EFFORT", raising=False)
    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    monkeypatch.setattr(inference, "no_think_call_kwargs", lambda _: {"reasoning_effort": None})
    assert asyncio.run(invoke(request("plan"))) == [{"text": "plan"}, {"done": True}]
    assert seen == {"max_tokens": 100, "temperature": 0.2, "reasoning_effort": None}


def test_planner_policy_overrides_and_empty_environment(monkeypatch):
    monkeypatch.setattr(inference, "no_think_call_kwargs", lambda _: {"reasoning_effort": None})
    monkeypatch.setenv("GENERAL_CHAT_PLANNER_ENABLE_THINKING", "")
    monkeypatch.setenv("GENERAL_CHAT_PLANNER_REASONING_EFFORT", "")
    assert inference._planner_options(object()) == {"reasoning_effort": None}
    monkeypatch.setenv("GENERAL_CHAT_PLANNER_ENABLE_THINKING", "false")
    monkeypatch.setenv("GENERAL_CHAT_PLANNER_REASONING_EFFORT", "minimal")
    assert inference._planner_options(object()) == {
        "reasoning_effort": "minimal", "chat_template_kwargs": {"enable_thinking": False}
    }


def test_truncated_plan_has_an_explicit_limit_error(monkeypatch):
    class Client:
        max_tokens = None

        async def start(self):
            pass

        async def close(self):
            pass

        async def chat_completion(self, messages, **kwargs):
            kwargs["metrics_sink"]["finish_reason"] = "length"
            return "partial"

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "endpoint"))
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    monkeypatch.setattr(inference, "no_think_call_kwargs", lambda _: {})
    assert asyncio.run(invoke(request("plan"))) == [{"error": "plan_limit"}]


@pytest.mark.parametrize("capacity,valid,budgets", [
    (300, True, [300]), (800, True, [600, 800]), (4096, False, [600]),
])
def test_empty_plan_retry_respects_grant_and_budget(monkeypatch, capacity, valid, budgets):
    calls = []

    class Client:
        max_tokens = capacity

        async def start(self):
            pass

        async def close(self):
            pass

        async def chat_completion(self, messages, **kwargs):
            calls.append(kwargs["max_tokens"])
            kwargs["metrics_sink"]["finish_reason"] = "length"
            return ""

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", "") if valid or not calls else None)
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    result = asyncio.run(invoke(request("plan")))
    assert result == [{"error": "plan_limit" if valid else "unauthorized"}]
    assert calls == budgets


def test_auto_plan_cannot_spend_a_second_attempt_inside_the_broker(monkeypatch):
    budgets = []

    class Client:
        max_tokens = 8192

        async def start(self):
            pass

        async def close(self):
            pass

        async def chat_completion(self, messages, **kwargs):
            budgets.append(kwargs["max_tokens"])
            kwargs["metrics_sink"]["finish_reason"] = "length"
            return ""

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", ""))
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    assert asyncio.run(invoke(request("auto_plan"))) == [{"error": "plan_limit"}]
    assert budgets == [2048]


def test_truncated_answer_diagnostics_exclude_provider_text(monkeypatch, caplog):
    class Client:
        max_tokens = 4096
        last_metrics = {"finish_reason": "length", "status": "private-status", "model": "private-model"}

        async def start(self):
            pass

        async def close(self):
            pass

        async def chat_completion_stream(self, messages, **kwargs):
            yield object()  # non-text reasoning

    monkeypatch.setattr(inference, "_peer_allowed", lambda _: True)
    monkeypatch.setattr(inference, "_models", lambda: ["Thinking"])
    monkeypatch.setattr(inference, "resolve_grant", lambda _: ("1", ""))
    monkeypatch.setattr(inference, "create_thinking_client", Client)
    assert asyncio.run(invoke(request())) == [{"error": "unavailable"}]
    assert "op=answer max_tokens=4096 finish_reason=length visible=False status=unknown" in caplog.text
    inference._report_completion("answer", 4096, {"finish_reason": "private-response"}, False)
    assert "private-" not in caplog.text
