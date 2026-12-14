"""Unified hybrid-model topology and per-lane reasoning controls.

One hybrid model (e.g. GigaChat 4, reasoning toggled per request through
``chat_template_kwargs``) can serve both chat modes (``llm_topology=
"unified"``), or two models can serve them separately (``"split"``, the
default). These tests pin the observable contracts: which endpoint each lane
talks to, which template control each request carries, how a live settings
save re-points the running clients, and how admission, health, the 409
guard, fallback and the short machine-shaped calls follow the topology.
"""

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

import app.services.llm_client as lc
from app.config import Settings, settings
from app.services.llm_client import LLMClient


@pytest.fixture(autouse=True)
def _patch_ssrf():
    with patch("app.services.llm_client.assert_url_safe"):
        yield


_LANE_FIELDS = (
    "ollama_chat_url",
    "chat_model",
    "chat_api_key",
    "instant_chat_url",
    "instant_chat_model",
    "instant_api_key",
    "instant_enable_thinking",
    "llm_topology",
    "thinking_reasoning_control",
    "instant_reasoning_control",
    "thinking_reasoning_effort",
    "editorial_chat_url",
    "editorial_chat_model",
    "editorial_enable_thinking",
    "editorial_reasoning_control",
    "lm_studio_ttl",
    "lm_studio_context_length",
    "instant_max_tokens",
    "thinking_max_tokens",
    "default_chat_mode",
)


@pytest.fixture(autouse=True)
def _lanes():
    """Meridian-shaped split deployment: GigaChat 4 thinking, LFM3 instant."""
    saved = {f: getattr(settings, f) for f in _LANE_FIELDS}
    settings.ollama_chat_url = "http://meridian:8015"
    settings.chat_model = "gigachat4-miniplus"
    settings.chat_api_key = ""
    settings.instant_chat_url = "http://meridian:8016"
    settings.instant_chat_model = "lfm3-1.7b"
    settings.instant_api_key = ""
    settings.instant_enable_thinking = False
    settings.llm_topology = "split"
    settings.thinking_reasoning_control = "auto"
    settings.instant_reasoning_control = "auto"
    settings.thinking_reasoning_effort = "high"
    settings.editorial_chat_url = ""
    settings.editorial_chat_model = ""
    settings.editorial_enable_thinking = False
    settings.editorial_reasoning_control = "enable_thinking"
    settings.lm_studio_ttl = 86400
    settings.lm_studio_context_length = 4096
    settings.instant_max_tokens = 4096
    settings.thinking_max_tokens = 32768
    settings.default_chat_mode = "thinking"
    yield
    for f, v in saved.items():
        setattr(settings, f, v)


# ---------------------------------------------------------------------------
# Fake transport: records every outgoing payload.
# ---------------------------------------------------------------------------


class _FakeResponse:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, payload):
        self._payload = payload
        self.text = json.dumps(payload)

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeHTTP:
    def __init__(self, message=None, finish_reason="stop"):
        self.posts: List[Dict[str, Any]] = []
        self._message = message or {"role": "assistant", "content": "ok"}
        self._finish = finish_reason

    async def post(self, url, json=None):
        self.posts.append({"url": url, "json": json})
        return _FakeResponse(
            {"choices": [{"message": self._message, "finish_reason": self._finish}]}
        )


async def _send(client: LLMClient, **kwargs) -> Dict[str, Any]:
    fake = _FakeHTTP()
    client._client = fake
    await client.chat_completion([{"role": "user", "content": "q"}], **kwargs)
    return fake.posts[0]["json"]


# ---------------------------------------------------------------------------
# Reasoning-control selection
# ---------------------------------------------------------------------------


class TestReasoningControlSelection:
    @pytest.mark.parametrize(
        "model,expected",
        [
            ("gigachat4-miniplus", {"reasoning": False}),
            ("ai-sage/GigaChat4-37B-A4B", {"reasoning": False}),
            ("lfm3-1.7b", {"enable_thinking": False}),
            ("LFM-3-Flash", {"enable_thinking": False}),
            ("qwen/qwen3.5-122b", {"enable_thinking": False}),
            # LFM 2.5 documents no verified control: fail open.
            ("lfm25-24b", None),
            ("my-hybrid-alias", None),
            ("", None),
            (None, None),
        ],
    )
    def test_auto_selects_by_verified_family(self, model, expected):
        assert lc.select_no_think_chat_template_kwargs(model) == expected

    def test_forced_controls_override_the_name(self):
        assert lc.select_no_think_chat_template_kwargs(
            "my-hybrid-alias", "reasoning"
        ) == {"reasoning": False}
        assert lc.select_no_think_chat_template_kwargs(
            "gigachat4", "enable_thinking"
        ) == {"enable_thinking": False}

    def test_none_control_never_sends_a_kwarg(self):
        assert lc.select_no_think_chat_template_kwargs("gigachat4", "none") is None

    def test_requests_no_think_recognises_both_keys(self):
        assert lc.requests_no_think({"reasoning": False})
        assert lc.requests_no_think({"enable_thinking": False})
        assert not lc.requests_no_think({"reasoning": True})
        assert not lc.requests_no_think(None)

    def test_settings_reject_unknown_controls(self):
        with pytest.raises(ValueError):
            Settings(_env_file=None, llm_topology="hybrid")
        with pytest.raises(ValueError):
            Settings(_env_file=None, thinking_reasoning_control="think_off")
        with pytest.raises(ValueError):
            Settings(_env_file=None, thinking_reasoning_effort="extreme")


# ---------------------------------------------------------------------------
# Split topology (Meridian layout)
# ---------------------------------------------------------------------------


class TestSplitTopology:
    async def test_thinking_lane_leaves_reasoning_on_and_carries_off_control(self):
        client = lc.create_thinking_client()
        payload = await _send(client)
        assert "chat_template_kwargs" not in payload, payload
        assert payload["reasoning_effort"] == "high"
        assert client.no_think_template_kwargs == {"reasoning": False}

    async def test_empty_reasoning_effort_omits_the_field(self):
        settings.thinking_reasoning_effort = ""
        payload = await _send(lc.create_thinking_client())
        assert "reasoning_effort" not in payload

    async def test_instant_lane_sends_lfm3_no_think_and_lm_studio_ttl(self):
        client = lc.create_instant_client()
        assert client.base_url == "http://meridian:8016"
        payload = await _send(client)
        assert payload["model"] == "lfm3-1.7b"
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        assert payload["ttl"] == 86400

    def test_instant_control_forced_for_aliased_model(self):
        settings.instant_chat_model = "instant-alias"
        settings.instant_reasoning_control = "enable_thinking"
        assert lc.create_instant_client().chat_template_kwargs == {
            "enable_thinking": False
        }

    def test_split_requires_the_instant_pair(self):
        settings.instant_chat_url = ""
        assert not lc.instant_endpoint_configured()
        with pytest.raises(lc.ModelNotConfiguredError):
            lc.create_instant_client()


# ---------------------------------------------------------------------------
# Unified topology
# ---------------------------------------------------------------------------


class TestUnifiedTopology:
    async def test_instant_lane_uses_thinking_pair_with_reasoning_off(self):
        settings.llm_topology = "unified"
        settings.instant_chat_url = ""
        settings.instant_chat_model = ""
        client = lc.create_instant_client()
        assert client.base_url == "http://meridian:8015"
        assert client.model == "gigachat4-miniplus"
        payload = await _send(client)
        assert payload["chat_template_kwargs"] == {"reasoning": False}
        # LM Studio residency fields are not sent to the shared server.
        assert "ttl" not in payload
        assert client.context_length is None

    def test_unified_ignores_instant_pair_and_uses_thinking_key(self):
        settings.llm_topology = "unified"
        settings.chat_api_key = "thinking-key"
        settings.instant_api_key = "instant-key"
        assert lc.instant_endpoint() == (
            "http://meridian:8015",
            "gigachat4-miniplus",
            "thinking-key",
        )

    def test_unified_uses_thinking_reasoning_control(self):
        settings.llm_topology = "unified"
        settings.chat_model = "hybrid-alias"
        settings.thinking_reasoning_control = "reasoning"
        settings.instant_reasoning_control = "enable_thinking"  # ignored
        assert lc.create_instant_client().chat_template_kwargs == {"reasoning": False}

    def test_unified_unconfigured_names_the_thinking_pair(self):
        settings.llm_topology = "unified"
        settings.ollama_chat_url = ""
        with pytest.raises(lc.ModelNotConfiguredError, match="unified model"):
            lc.create_instant_client()

    def test_instant_enable_thinking_still_opts_out(self):
        settings.llm_topology = "unified"
        settings.instant_enable_thinking = True
        client = lc.create_instant_client()
        assert not client.chat_template_kwargs
        assert client.no_think_template_kwargs == {"reasoning": False}


# ---------------------------------------------------------------------------
# Editorial lane
# ---------------------------------------------------------------------------


class TestEditorialControl:
    def test_fallback_to_thinking_model_uses_thinking_control(self):
        client = lc.create_editorial_client()
        assert client.base_url == "http://meridian:8015"
        assert client.chat_template_kwargs == {"reasoning": False}

    def test_explicit_editorial_model_keeps_legacy_enable_thinking(self):
        settings.editorial_chat_url = "http://meridian:8200"
        settings.editorial_chat_model = "custom-editorial-27b"
        client = lc.create_editorial_client()
        assert client.chat_template_kwargs == {"enable_thinking": False}

    def test_editorial_control_is_configurable(self):
        settings.editorial_chat_url = "http://meridian:8200"
        settings.editorial_chat_model = "editorial-gigachat-alias"
        settings.editorial_reasoning_control = "reasoning"
        assert lc.create_editorial_client().chat_template_kwargs == {"reasoning": False}


# ---------------------------------------------------------------------------
# Short machine-shaped calls
# ---------------------------------------------------------------------------


class TestNoThinkCallKwargs:
    async def test_thinking_client_short_call_switches_reasoning_off(self):
        client = lc.create_thinking_client()
        payload = await _send(client, max_tokens=20, **lc.no_think_call_kwargs(client))
        assert payload["chat_template_kwargs"] == {"reasoning": False}
        assert "reasoning_effort" not in payload

    def test_duck_typed_clients_get_no_overrides(self):
        assert lc.no_think_call_kwargs(object()) == {}

    def test_unknown_family_only_strips_reasoning_effort(self):
        client = LLMClient(base_url="http://x:1", model="mystery", cb_name="t")
        assert lc.no_think_call_kwargs(client) == {"reasoning_effort": None}

    async def test_title_generation_sends_no_think(self):
        from app.api.routes import chat as chat_routes

        client = lc.create_thinking_client()
        fake = _FakeHTTP(message={"role": "assistant", "content": "Night shift"})
        client._client = fake
        # Stub the DB pool so the whole title path runs without swallowing
        # errors (the route uses ``async with pool.connection_async()``).
        from contextlib import asynccontextmanager
        from unittest.mock import MagicMock

        conn = MagicMock()
        conn.execute.return_value.fetchone = MagicMock(return_value=("New Chat",))

        class _Pool:
            @asynccontextmanager
            async def connection_async(self):
                yield conn

        with patch.object(chat_routes, "get_pool", return_value=_Pool()):
            await chat_routes._auto_name_session(1, "deploy checklist", client)
        assert fake.posts, "title generation must call the model"
        payload = fake.posts[0]["json"]
        assert payload["max_tokens"] == 20
        assert payload["chat_template_kwargs"] == {"reasoning": False}
        assert "reasoning_effort" not in payload

    def test_starvation_is_logged_for_reasoning_only_length_stop(self, caplog):
        client = lc.create_thinking_client()
        client._client = _FakeHTTP(
            message={"role": "assistant", "content": "", "reasoning_content": "hmm"},
            finish_reason="length",
        )
        with caplog.at_level("WARNING"):
            out = asyncio.run(
                client.chat_completion([{"role": "user", "content": "q"}], max_tokens=8)
            )
        assert out == ""
        assert "whole 8-token budget reasoning" in caplog.text


# ---------------------------------------------------------------------------
# Live settings save (hot rebind)
# ---------------------------------------------------------------------------


def _app(thinking, instant):
    return SimpleNamespace(
        state=SimpleNamespace(
            thinking_llm_client=thinking,
            instant_llm_client=instant,
            llm_client=thinking,
            rag_engine=None,
            llm_health_checker=None,
            background_processor=None,
            multimodal_client=None,
        )
    )


class TestHotRebindTopology:
    def test_switching_topology_repoints_the_running_instant_client(self):
        from app.api.routes.settings import SettingsUpdate, _hot_rebind_llm_clients

        thinking = lc.create_thinking_client()
        instant = lc.create_instant_client()
        app = _app(thinking, instant)

        settings.llm_topology = "unified"
        _hot_rebind_llm_clients(app, SettingsUpdate(llm_topology="unified"))
        assert instant.base_url == "http://meridian:8015"
        assert instant.model == "gigachat4-miniplus"
        assert instant.chat_template_kwargs == {"reasoning": False}
        assert instant.ttl is None

        settings.llm_topology = "split"
        _hot_rebind_llm_clients(app, SettingsUpdate(llm_topology="split"))
        assert instant.base_url == "http://meridian:8016"
        assert instant.model == "lfm3-1.7b"
        assert instant.chat_template_kwargs == {"enable_thinking": False}
        assert instant.ttl == 86400

    def test_unified_instant_follows_thinking_model_change(self):
        from app.api.routes.settings import SettingsUpdate, _hot_rebind_llm_clients

        settings.llm_topology = "unified"
        thinking = lc.create_thinking_client()
        instant = lc.create_instant_client()
        app = _app(thinking, instant)

        settings.chat_model = "qwen3.5-hybrid"
        _hot_rebind_llm_clients(app, SettingsUpdate(chat_model="qwen3.5-hybrid"))
        assert thinking.model == instant.model == "qwen3.5-hybrid"
        assert instant.chat_template_kwargs == {"enable_thinking": False}
        assert thinking.no_think_template_kwargs == {"enable_thinking": False}

    def test_reasoning_effort_change_reaches_live_thinking_client(self):
        from app.api.routes.settings import SettingsUpdate, _hot_rebind_llm_clients

        thinking = lc.create_thinking_client()
        app = _app(thinking, lc.create_instant_client())
        settings.thinking_reasoning_effort = ""
        _hot_rebind_llm_clients(app, SettingsUpdate(thinking_reasoning_effort=""))
        assert thinking.reasoning_effort is None

    def test_unified_activates_instant_on_unconfigured_split_boot(self):
        from app.api.routes.settings import SettingsUpdate, _hot_rebind_llm_clients

        settings.instant_chat_url = ""
        settings.instant_chat_model = ""
        thinking = lc.create_thinking_client()
        app = _app(thinking, None)
        settings.llm_topology = "unified"
        _hot_rebind_llm_clients(app, SettingsUpdate(llm_topology="unified"))
        activated = app.state.instant_llm_client
        assert activated is not None and activated is not thinking
        assert activated.model == "gigachat4-miniplus"


# ---------------------------------------------------------------------------
# Gates that must follow the topology
# ---------------------------------------------------------------------------


class TestTopologyGates:
    def test_409_guard_accepts_instant_in_unified_without_instant_pair(self):
        from fastapi import HTTPException

        from app.api.routes.chat import require_mode_configured

        settings.instant_chat_url = ""
        settings.instant_chat_model = ""
        with pytest.raises(HTTPException) as exc:
            require_mode_configured("instant")
        assert exc.value.status_code == 409
        settings.llm_topology = "unified"
        require_mode_configured("instant")  # no raise

    def test_admission_class_follows_resolved_mode(self):
        from app.api.routes.chat import admission_class_for_mode
        from app.models.chat_mode import ChatMode
        from app.services.admission import AdmissionClass

        assert admission_class_for_mode(ChatMode.INSTANT) is AdmissionClass.INSTANT
        assert admission_class_for_mode(ChatMode.THINKING) is AdmissionClass.CHAT
        settings.default_chat_mode = "instant"
        assert admission_class_for_mode(None) is AdmissionClass.INSTANT

    def test_unified_maps_instant_admission_to_the_shared_llm_budget(self):
        from app.services.admission import AdmissionClass, AdmissionController

        split = AdmissionController.from_settings(settings)
        assert split.class_budgets[AdmissionClass.INSTANT] == "instant"
        settings.llm_topology = "unified"
        unified = AdmissionController.from_settings(settings)
        assert unified.class_budgets[AdmissionClass.INSTANT] == "llm"

    def test_settings_instant_configured_is_topology_aware(self):
        from app.api.routes.settings import _build_settings_dict

        settings.instant_chat_url = ""
        assert _build_settings_dict()["instant_configured"] is False
        settings.llm_topology = "unified"
        assert _build_settings_dict()["instant_configured"] is True

    def test_draft_pipeline_instant_degrades_to_thinking_when_unconfigured(self):
        from app.services import draft_pipeline

        settings.instant_chat_url = ""
        settings.instant_chat_model = ""
        assert draft_pipeline._provider_model_name("instant") == "gigachat4-miniplus"
        assert draft_pipeline._provider_base_url("instant") == "http://meridian:8015"


class TestHealthTopology:
    def test_unified_probes_the_shared_endpoint_once(self):
        from app.services.llm_health import LLMHealthChecker

        calls = []

        class _Probe:
            async def chat_completion(self, messages, max_tokens=None, **kw):
                calls.append(max_tokens)
                return "ok"

        settings.llm_topology = "unified"
        checker = LLMHealthChecker(thinking_client=_Probe(), instant_client=_Probe())
        with patch.object(LLMHealthChecker, "check_editorial") as editorial:
            async def _ok():
                return {"ok": True}

            editorial.side_effect = _ok
            modes = asyncio.run(checker.check_chat_modes())
        assert modes["thinking"] is True and modes["instant"] is True
        assert len(calls) == 1

    def test_editorial_health_falls_back_to_thinking_url(self):
        from app.services.llm_health import LLMHealthChecker

        seen = []

        class _Resp:
            status_code = 200

        class _Client:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url):
                seen.append(url)
                return _Resp()

        with patch("app.services.llm_health.httpx.AsyncClient", _Client):
            result = asyncio.run(LLMHealthChecker().check_editorial())
        assert result["ok"] is True
        assert seen == ["http://meridian:8015/v1/models"]

    def test_rebind_wires_late_thinking_client_into_check_chat(self):
        from app.services.llm_health import LLMHealthChecker

        checker = LLMHealthChecker()
        client = lc.create_thinking_client()
        checker.rebind_clients(thinking_client=client)
        assert checker._llm_client is client


# ---------------------------------------------------------------------------
# Engine: fallback budget/mode and agentic mode routing
# ---------------------------------------------------------------------------


class TestEngineFallbackAndAgentic:
    def _engine(self, thinking, instant):
        from app.services.rag_engine import RAGEngine

        engine = RAGEngine.__new__(RAGEngine)
        engine.llm_client = thinking
        engine._thinking_client_override = thinking
        engine._instant_client_override = instant
        return engine

    def test_fallback_budget_is_capped_at_candidate_default(self):
        thinking = lc.create_thinking_client()
        instant = lc.create_instant_client()
        engine = self._engine(thinking, instant)
        messages = [
            {"role": "system", "content": "System instructions for a short chat."},
            {"role": "user", "content": "What is the answer?"},
        ]
        from app.services.token_accounting import chat_prompt_token_count

        prompt_tokens = chat_prompt_token_count(messages)
        thinking_remaining = engine._candidate_context_limit(thinking) - prompt_tokens
        instant_remaining = engine._candidate_context_limit(instant) - prompt_tokens
        assert engine._candidate_max_tokens(thinking, thinking, 32768, messages) == min(
            32768, thinking_remaining
        )
        assert engine._candidate_max_tokens(instant, thinking, 32768, messages) == min(
            4096, instant_remaining
        )
        assert engine._candidate_max_tokens(instant, thinking, 1000, messages) == min(
            1000, instant_remaining
        )

    def test_cross_lane_fallback_reports_the_serving_mode(self):
        thinking = lc.create_thinking_client()
        instant = lc.create_instant_client()
        engine = self._engine(thinking, instant)
        assert engine._fallback_mode(thinking, thinking) is None
        assert engine._fallback_mode(instant, thinking) == "instant"
        assert engine._fallback_mode(thinking, instant) == "thinking"

    async def test_stream_fallback_emits_mode_and_capped_budget(self):
        thinking = lc.create_thinking_client()
        instant = lc.create_instant_client()
        engine = self._engine(thinking, instant)
        seen: List[Dict[str, Any]] = []

        async def _fail(messages, **kw):
            seen.append({"client": "thinking", **kw})
            raise lc.LLMError("down")
            yield  # pragma: no cover

        async def _ok(messages, **kw):
            seen.append({"client": "instant", **kw})
            yield "answer"

        thinking.chat_completion_stream = _fail
        instant.chat_completion_stream = _ok
        out = [c async for c in engine._stream_llm_response([], client=thinking, max_tokens=32768)]
        assert {"type": "mode", "mode": "instant"} in out
        assert {"type": "content", "content": "answer"} in out
        assert seen[1] == {"client": "instant", "max_tokens": 4096}

    def test_agentic_planner_uses_instant_client_in_both_modes(self):
        import test_agentic_control_parity as parity

        import app.services.rag_engine as rag_engine
        from app.models.chat_mode import ChatMode
        from app.services.agentic_planner import AgenticResult
        from app.services.rag_engine import RAGEngine

        saved = {
            a: getattr(settings, a)
            for a in ("agentic_rag_enabled", "wiki_enabled", "retrieval_top_k")
        }
        settings.agentic_rag_enabled = True
        settings.wiki_enabled = False
        try:
            thinking = lc.create_thinking_client()
            instant = lc.create_instant_client()
            engine = RAGEngine(
                embedding_service=parity._FakeEmbeddingService(),
                vector_store=parity._FakeVectorStore(),
                memory_store=parity._FakeMemoryStore(),
                llm_client=thinking,
                thinking_client=thinking,
                instant_client=instant,
            )
            used = []

            class _Planner:
                def __init__(self, registry, llm_client=None, **kw):
                    used.append(llm_client)

                async def plan_and_execute(self, query, vault_id=None):
                    return AgenticResult(output="a", all_sources=[], rounds=1)

            async def _run(mode):
                async for _ in engine.query("q", [], stream=False, vault_id=1, mode=mode):
                    pass

            with patch.object(rag_engine, "AgenticPlanner", _Planner):
                asyncio.run(_run(ChatMode.INSTANT))
                asyncio.run(_run(ChatMode.THINKING))
            assert used == [instant, instant]
        finally:
            for a, v in saved.items():
                setattr(settings, a, v)


# ---------------------------------------------------------------------------
# Persistence / provenance of aliased editorial settings
# ---------------------------------------------------------------------------


class TestAliasedSettingsPlumbing:
    def test_replay_validation_reads_aliased_fields(self):
        from app.lifespan import _validate_setting_value, _validation_key

        assert _validation_key("editorial_chat_url") == "DRAFT_EDITORIAL_CHAT_URL"
        assert _validation_key("chat_model") == "chat_model"
        assert _validate_setting_value("editorial_reasoning_control", "reasoning")
        assert not _validate_setting_value("editorial_reasoning_control", "bogus")

    def test_editorial_fields_are_persisted_and_redacted(self):
        from app.api.routes.settings import (
            ALLOWED_FIELDS,
            INFRA_REDACTED_FIELDS,
        )

        for field in (
            "llm_topology",
            "thinking_reasoning_control",
            "editorial_chat_url",
            "lm_studio_ttl",
        ):
            assert field in ALLOWED_FIELDS
        assert "editorial_chat_url" in INFRA_REDACTED_FIELDS
        assert "editorial_chat_model" in INFRA_REDACTED_FIELDS

    def test_settings_update_validates_new_fields(self):
        from pydantic import ValidationError

        from app.api.routes.settings import SettingsUpdate

        with pytest.raises(ValidationError):
            SettingsUpdate(llm_topology="both")
        with pytest.raises(ValidationError):
            SettingsUpdate(instant_reasoning_control="off")
        with pytest.raises(ValidationError):
            SettingsUpdate(editorial_chat_url="ftp://x")
        with pytest.raises(ValidationError):
            SettingsUpdate(lm_studio_ttl=0)
        assert SettingsUpdate(editorial_chat_model="").editorial_chat_model == ""

    def test_env_provenance_badge_resolves_aliases(self, monkeypatch):
        from app.api.routes.settings import _compute_effective_sources

        monkeypatch.setenv("DRAFT_EDITORIAL_CHAT_URL", "http://meridian:8200")
        assert _compute_effective_sources(None)["editorial_chat_url"] == "env"


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


class TestReviewFollowUps:
    def test_draft_room_preflight_ignores_stale_instant_url_in_unified(self):
        from app.api.routes import draft_room

        settings.llm_topology = "unified"  # INSTANT_CHAT_URL left over from split
        assert draft_room._provider_base_url_for_mode("instant") == "http://meridian:8015"
        settings.llm_topology = "split"
        assert draft_room._provider_base_url_for_mode("instant") == "http://meridian:8016"

    def test_editorial_fallback_keeps_legacy_control_for_aliased_thinking_model(self):
        settings.chat_model = "thinker"  # a Qwen build served under an alias
        assert lc.create_editorial_client().chat_template_kwargs == {
            "enable_thinking": False
        }
        settings.thinking_reasoning_control = "none"
        assert not lc.create_editorial_client().chat_template_kwargs

    async def test_evaluator_retry_respects_explicit_none_control(self):
        from app.services.retrieval_evaluator import RetrievalEvaluator

        settings.instant_chat_model = "qwen3.5-instant"
        settings.instant_reasoning_control = "none"
        client = lc.create_instant_client()
        assert client.no_think_template_kwargs is None
        calls = []

        async def _fake(messages, **kw):
            calls.append(kw)
            return ""

        client.chat_completion = _fake
        evaluator = RetrievalEvaluator(client)
        try:
            await evaluator.evaluate("q", [{"text": "chunk", "id": "1"}])
        except Exception:
            pass
        assert len(calls) == 2, calls
        assert "chat_template_kwargs" not in calls[1]

    def test_unknown_model_warning_is_logged_once(self, caplog):
        lc._NO_CONTROL_WARNED.discard("warn-once-model")
        with caplog.at_level("WARNING"):
            lc.select_no_think_chat_template_kwargs("warn-once-model")
            lc.select_no_think_chat_template_kwargs("warn-once-model")
        assert caplog.text.count("warn-once-model") == 1



# ---------------------------------------------------------------------------
# Swarm PR review follow-ups (F-001 .. F-003)
# ---------------------------------------------------------------------------


class TestFallbackModeOnlyOnContent:
    async def test_failed_fallback_does_not_rebadge_the_turn(self):
        thinking = lc.create_thinking_client()
        instant = lc.create_instant_client()
        from app.services.rag_engine import RAGEngine

        engine = RAGEngine.__new__(RAGEngine)
        engine.llm_client = thinking
        engine._thinking_client_override = thinking
        engine._instant_client_override = instant

        async def _fail(messages, **kw):
            raise lc.LLMError("down")
            yield  # pragma: no cover

        thinking.chat_completion_stream = _fail
        instant.chat_completion_stream = _fail
        out = [c async for c in engine._stream_llm_response([], client=thinking, max_tokens=64)]
        assert not [c for c in out if c.get("type") == "mode"], out
        assert out[-1]["type"] == "error"


def _sse_payloads(frames: List[str]) -> List[Dict[str, Any]]:
    out = []
    for frame in frames:
        text = frame if isinstance(frame, str) else frame.decode("utf-8", "replace")
        for line in text.splitlines():
            if line.startswith("data: "):
                out.append(json.loads(line[len("data: "):]))
    return out


class TestChatRouteFallbackWiring:
    async def test_stream_route_forwards_fallback_mode_after_requested_mode(self):
        from app.api.routes import chat as chat_routes
        from app.models.chat_mode import ChatMode

        class _Engine:
            async def query(self, *args, **kwargs):
                yield {"type": "mode", "mode": "instant"}
                yield {"type": "content", "content": "answer"}
                yield {"type": "done", "sources": [], "memories_used": []}

        response = chat_routes.stream_chat_response(
            "q", [], _Engine(), mode=ChatMode.THINKING
        )
        frames = [f async for f in response.body_iterator]
        modes = [p["mode"] for p in _sse_payloads(frames) if p.get("type") == "mode"]
        assert modes == ["thinking", "instant"]

    async def test_stream_route_admits_the_requested_mode_class(self):
        from contextlib import asynccontextmanager

        from app.api.routes import chat as chat_routes
        from app.models.chat_mode import ChatMode
        from app.services.admission import AdmissionClass

        admitted = []

        class _Controller:
            async def queue_depth(self, cls):
                return 0

            @asynccontextmanager
            async def admit(self, cls, **kw):
                admitted.append(cls)
                yield

        class _Engine:
            async def query(self, *args, **kwargs):
                yield {"type": "content", "content": "a"}
                yield {"type": "done", "sources": [], "memories_used": []}

        with patch.object(chat_routes, "get_admission_controller", return_value=_Controller()):
            for mode in (ChatMode.INSTANT, ChatMode.THINKING):
                response = chat_routes.stream_chat_response("q", [], _Engine(), mode=mode)
                [f async for f in response.body_iterator]
        assert admitted == [AdmissionClass.INSTANT, AdmissionClass.CHAT]


class TestShortCallNoThinkPayloads:
    async def test_contextual_chunking_switches_reasoning_off(self):
        from app.services.chunking import ProcessedChunk
        from app.services.contextual_chunking import ContextualChunker

        client = lc.create_thinking_client()
        fake = _FakeHTTP(message={"role": "assistant", "content": "Context."})
        client._client = fake
        chunk = ProcessedChunk(text="Deploy at night.", metadata={}, chunk_index=0)
        await ContextualChunker(client).contextualize_chunks(
            "Deploy at night. Check backups.", [chunk], "runbook.md"
        )
        payload = fake.posts[0]["json"]
        assert payload["chat_template_kwargs"] == {"reasoning": False}
        assert "reasoning_effort" not in payload

    async def test_chunk_enrichment_switches_reasoning_off(self):
        from app.services.chunk_enrichment import ChunkEnrichmentService

        client = lc.create_thinking_client()
        fake = _FakeHTTP(message={"role": "assistant", "content": '{"summary": "s"}'})
        client._client = fake
        await ChunkEnrichmentService(client)._generate_enrichment("c1", "text", "Doc", "Sec")
        payload = fake.posts[0]["json"]
        assert payload["chat_template_kwargs"] == {"reasoning": False}
        assert "reasoning_effort" not in payload

    async def test_curator_payload_carries_family_no_think(self):
        from app.services import wiki_curator_client as wcc

        posted = []

        class _Resp:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"choices": [{"message": {"content": "{}"}}]}

        class _Client:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, json=None, headers=None):
                posted.append(json)
                return _Resp()

        client = wcc.CuratorClient(base_url="http://meridian:8015", model="gigachat4-miniplus")
        with patch.object(wcc, "assert_curator_url_safe"), patch.object(wcc.httpx, "AsyncClient", _Client):
            try:
                await client.propose([{"role": "user", "content": "x"}])
            except ValueError:
                pass  # response parsing is out of scope; the payload is asserted below
        assert posted and posted[0]["chat_template_kwargs"] == {"reasoning": False}

    async def test_multimodal_payload_carries_family_no_think(self):
        from app.services import multimodal_enrichment as mm

        posted = []

        class _Resp:
            status_code = 200

            def json(self):
                return {"choices": [{"message": {"content": "{}"}}]}

            def raise_for_status(self):
                return None

        class _HTTP:
            async def post(self, url, json=None, headers=None):
                posted.append(json)
                return _Resp()

        client = mm.MultimodalProviderClient(base_url="http://meridian:8017", model="lfm3-flash")
        client._client = _HTTP()
        with patch.object(mm.MultimodalProviderClient, "_assert_policy"):
            try:
                await client.chat_multimodal([{"role": "user", "content": "x"}], max_tokens=64)
            except mm.MultimodalProviderError:
                pass  # response handling is out of scope; the payload is asserted below
        assert posted and posted[0]["chat_template_kwargs"] == {"enable_thinking": False}

    async def test_model_checker_probes_unified_instant_on_thinking_pair(self):
        from app.services import model_checker as mc

        settings.llm_topology = "unified"
        probed = []

        async def _check(self, client, url, model, headers=None):
            probed.append((url, model))
            return {"available": True}

        with patch.object(mc.ModelChecker, "_check_model_availability", _check), patch.object(
            mc, "assert_url_safe"
        ):
            await mc.ModelChecker().check_models()
        assert ("http://meridian:8015", "gigachat4-miniplus") in probed
        assert ("http://meridian:8016", "lfm3-1.7b") not in probed


class TestDraftRoomPreflightTransport:
    async def test_reachability_probe_revalidates_addresses(self):
        from app.api.routes import draft_room
        from app.services.ssrf_transport import SSRFSafeTransport

        seen = {}

        class _Resp:
            status_code = 200

        class _Client:
            def __init__(self, **kw):
                seen.update(kw)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url):
                return _Resp()

        with patch.object(draft_room.httpx, "AsyncClient", _Client):
            assert await draft_room._provider_reachable("http://meridian:8015")
        assert isinstance(seen.get("transport"), SSRFSafeTransport)
        assert seen.get("follow_redirects") is False
