"""Issue #1289: the Draft Room provider-policy gate must not resolve DNS on the
event-loop thread, at both request-path sites.

- the per-call re-check in ``DraftPipeline._provider_call`` (before EVERY model call)
- the enqueue/preflight gate ``draft_room._preflight_providers``

Thread identity is asserted directly: the recording ``getaddrinfo`` notes whether
the calling thread has a running event loop (the loop thread does; an
``asyncio.to_thread`` worker does not). Same technique as
``test_ssrf_curator_optin_cgnat_offloop.py`` (issue #1251).

Because the allowlist gate runs BEFORE DNS, a disallowed origin never resolves at
all -- so the off-loop assertions use an ALLOWLISTED hostname, which is the only
shape that can discriminate a regression at either call site.
"""

from __future__ import annotations

import asyncio
import socket
import types

import pytest

from app.api.routes import draft_room
from app.config import settings
from app.services import draft_pipeline
from app.services.draft_provider_policy import (
    ProviderPolicyError,
    assert_provider_allowed,
)

PROVIDER_URL = "https://provider.example.test"
# A public address, so the SSRF blocklist (the second gate) passes too.
PUBLIC_IP = "93.184.216.34"


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.fixture()
def dns_recorder(monkeypatch):
    """Record, per getaddrinfo call, whether it ran on the event-loop thread."""
    calls: list[bool] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        calls.append(_on_loop())
        resolved_port = port if isinstance(port, int) else 443
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (PUBLIC_IP, resolved_port),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        settings, "draft_allowed_model_origins", [PROVIDER_URL], raising=False
    )
    monkeypatch.setattr(settings, "draft_sensitive_allowed_model_origins", [], raising=False)
    monkeypatch.setattr(settings, "draft_room_enabled", True, raising=False)
    return calls


class _FakePipeline:
    """Minimal stand-in so the real ``_provider_call`` body can be driven."""

    _current_stage = "draft"

    def __init__(self) -> None:
        self._ctx = types.SimpleNamespace(sensitive=False, transient_retry_limit=0)
        self._budget = types.SimpleNamespace(model_calls=0)
        self.completions = 0
        self.records: list[object] = []

    def _check_deadline(self) -> None:  # pragma: no cover - trivial seam
        return None

    def _check_model_call_budget(self) -> None:  # pragma: no cover - trivial seam
        return None

    async def _check_cancel(self) -> None:  # pragma: no cover - trivial seam
        return None

    def _record_provider_call(self, record: object) -> None:
        self.records.append(record)

    async def _complete_bounded(self, prompt, rendered, response_format=None):
        self.completions += 1
        raise RuntimeError("provider exploded")


async def test_provider_call_rechecks_policy_off_the_loop(dns_recorder, monkeypatch):
    """AC1: the per-call gate resolves DNS off the loop, before the model call."""
    monkeypatch.setattr(draft_pipeline, "_provider_base_url", lambda mode: PROVIDER_URL)
    assert_provider_allowed(PROVIDER_URL, sensitive=False)
    dns_recorder.clear()

    pipeline = _FakePipeline()
    prompt = types.SimpleNamespace(logical_mode="thinking")
    with pytest.raises(draft_pipeline.CompileFailure):
        await draft_pipeline._CompileRun._provider_call(pipeline, prompt, "rendered")

    assert dns_recorder, "the per-call agent gate never reached DNS"
    assert not any(dns_recorder), f"getaddrinfo ran on the event loop: {dns_recorder}"
    assert pipeline.completions == 1


async def test_policy_revoked_between_calls_blocks_the_completion(
    dns_recorder, monkeypatch
):
    """AC1: the allowlist is re-checked before EVERY call, not once per job."""
    monkeypatch.setattr(draft_pipeline, "_provider_base_url", lambda mode: PROVIDER_URL)
    pipeline = _FakePipeline()
    prompt = types.SimpleNamespace(logical_mode="thinking")

    with pytest.raises(draft_pipeline.CompileFailure) as first:
        await draft_pipeline._CompileRun._provider_call(pipeline, prompt, "rendered")
    assert first.value.code != "provider_origin_not_allowed"
    assert pipeline.completions == 1

    monkeypatch.setattr(settings, "draft_allowed_model_origins", [], raising=False)
    before = pipeline.completions
    # The gate sits BEFORE the transport try-block, so a rejection propagates as
    # ProviderPolicyError (the route layer renders it as the 503 envelope).
    with pytest.raises(ProviderPolicyError) as second:
        await draft_pipeline._CompileRun._provider_call(pipeline, prompt, "rendered")

    assert second.value.code == "provider_origin_not_allowed"
    assert pipeline.completions == before, (
        "a revoked policy must fail before the model call is issued"
    )


async def test_preflight_policy_gate_runs_off_the_loop(dns_recorder, monkeypatch):
    """AC2: the enqueue preflight resolves DNS off the loop for an allowed origin."""
    monkeypatch.setattr(
        draft_room, "_provider_base_url_for_mode", lambda mode: PROVIDER_URL
    )

    async def _reachable(url: str) -> bool:
        return True

    monkeypatch.setattr(draft_room, "_provider_reachable", _reachable)

    assert_provider_allowed(PROVIDER_URL, sensitive=False)
    dns_recorder.clear()

    await draft_room._preflight_providers(False)

    assert dns_recorder, "the preflight never reached DNS"
    assert not any(dns_recorder), f"getaddrinfo ran on the event loop: {dns_recorder}"


async def test_preflight_disallowed_origin_keeps_its_envelope(dns_recorder, monkeypatch):
    """AC2: a rejected origin keeps the 503 code and never resolves or probes."""
    monkeypatch.setattr(settings, "draft_allowed_model_origins", [], raising=False)
    monkeypatch.setattr(
        draft_room, "_provider_base_url_for_mode", lambda mode: PROVIDER_URL
    )
    probed: list[str] = []

    async def _reachable(url: str) -> bool:
        probed.append(url)
        return True

    monkeypatch.setattr(draft_room, "_provider_reachable", _reachable)
    dns_recorder.clear()

    with pytest.raises(draft_room.DraftRoomHTTPError) as excinfo:
        await draft_room._preflight_providers(False)

    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "provider_origin_not_allowed"
    assert dns_recorder == [], "a rejected origin must never reach DNS"
    assert probed == [], "a rejected origin must never be probed"
