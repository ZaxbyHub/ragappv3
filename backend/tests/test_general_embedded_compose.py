"""Deployment isolation contracts for the embedded General Chat overlay."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from general_chat import main, readiness, worker

ENDPOINT = "http://donsetch:8081/mcp"


def test_embedded_overlay_keeps_api_private_and_policy_fail_closed():
    root = Path(__file__).resolve().parents[2]
    overlay = yaml.safe_load((root / "docker-compose.general-chat-embedded.yml").read_text(encoding="utf-8"))
    services = overlay["services"]
    chat = services["general-chat"]
    app = services["knowledgevault"]
    worker = services["general-research"]
    assert "ports" not in chat
    assert "--uds" in chat["command"]
    assert "/app/general-api/chat.sock" in chat["command"]
    assert "general_api:/app/general-api" in chat["volumes"]
    assert "general_api:/app/general-api:ro" in app["volumes"]
    assert "general_grants:/app/grants:ro" in chat["volumes"]
    assert "research_socket:/app/research:ro" in chat["volumes"]
    assert "parser_socket:/app/parser:ro" in chat["volumes"]
    assert "research_socket:/app/research" in worker["volumes"]
    assert "parser_socket:/app/parser" in services["general-parser"]["volumes"]
    assert "networks" not in app
    assert "general-research" not in chat.get("depends_on", {})
    assert "${GENERAL_CHAT_POLICY_DIRECTORY:-general_policy}:/app/general-policy:ro" in worker["volumes"]
    for name in ("knowledgevault", "general-chat", "general-research"):
        env = services[name]["environment"]
        assert env["GENERAL_CHAT_EMBEDDED"] == "1"
        assert env["GENERAL_CHAT_MCP_ENDPOINTS"] == "${GENERAL_CHAT_MCP_ENDPOINTS:-}"
        assert env["GENERAL_CHAT_APPROVED_MCP_ENDPOINT"] == "${GENERAL_CHAT_APPROVED_MCP_ENDPOINT:-}"
    assert services["general-parser"]["network_mode"] == "none"
    assert chat["network_mode"] == "none"
    assert not {"networks", "expose", "env_file"} & chat.keys()
    assert "general_inference" not in overlay["networks"]
    assert "general_grants:/app/grants" in app["volumes"]
    for other in (worker, services["general-parser"]):
        assert not any(mount.startswith("general_grants:") for mount in other["volumes"])
    for service in services.values():
        env = service.get("environment", {})
        assert not {"GENERAL_CHAT_MODEL_URL", "GENERAL_CHAT_MODELS", "CHAT_API_KEY",
                    "INSTANT_API_KEY"} & env.keys()
    for control in ("GENERAL_CHAT_PLANNER_ENABLE_THINKING", "GENERAL_CHAT_PLANNER_REASONING_EFFORT"):
        assert control in app["environment"]
        assert control not in chat["environment"]
    assert worker["networks"] == ["general_research"]
    assert all(network["internal"] for network in overlay["networks"].values())


@pytest.mark.asyncio
@pytest.mark.parametrize("models, status", [(["Thinking"], 200), ([], 503)])
async def test_chat_readiness_requires_inherited_mode_without_research(monkeypatch, models, status):
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.delenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT", raising=False)
    monkeypatch.setattr(readiness, "settings", SimpleNamespace(
        configured=lambda: True,
    ))
    calls = []

    async def model_list():
        calls.append("socket")
        return models

    monkeypatch.setattr(readiness, "list_embedded_models", model_list)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://chat") as api:
        response = await api.get("/ready")
    assert calls == ["socket"]
    assert response.status_code == status
    if status == 200:
        assert response.content == b"0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy_age", "search_ready", "expected"),
    [
        pytest.param(300, True, True, id="fresh-at-300-seconds"),
        pytest.param(301, True, False, id="stale-at-301-seconds"),
        pytest.param(-1, True, False, id="future-policy-timestamp"),
        pytest.param(300, False, False, id="search-not-ready"),
    ],
)
async def test_web_ready_uses_worker_socket_and_current_policy(
    monkeypatch, tmp_path, policy_age, search_ready, expected
):
    now = 1_800_000_000
    socket_path = "/run/general-research/worker.sock"
    policy_path = tmp_path / "ready.json"
    policy_path.write_text(
        json.dumps(
            {
                "endpoint": ENDPOINT,
                "checked_at": now - policy_age,
                "dns_public_only": True,
                "connections_public_only": True,
                "redirects_public_only": True,
                "search_ready": search_ready,
                "fetch_ready": True,
                "renderer": "disabled",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", ENDPOINT)
    monkeypatch.setenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("GENERAL_CHAT_RESEARCH_SOCKET", socket_path)
    monkeypatch.setattr(worker, "_POLICY", policy_path)
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(readiness, "settings", SimpleNamespace(endpoints=(ENDPOINT,)))

    socket_transports = []
    client_options = []
    ready_statuses = []
    real_async_client = httpx.AsyncClient
    real_asgi_transport = httpx.ASGITransport

    class CapturingTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.delegate = real_asgi_transport(app=worker.app)

        async def handle_async_request(self, request):
            response = await self.delegate.handle_async_request(request)
            ready_statuses.append(response.status_code)
            return response

        async def aclose(self):
            await self.delegate.aclose()

    def socket_transport(**kwargs):
        socket_transports.append(kwargs)
        return CapturingTransport()

    def client_factory(*args, **kwargs):
        client_options.append(kwargs)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", socket_transport)
    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    assert await readiness.web_ready(ENDPOINT) is expected
    assert ready_statuses == [204 if expected else 503]
    assert socket_transports == [{"uds": socket_path, "trust_env": False}]
    assert {
        key: client_options[0][key]
        for key in ("trust_env", "follow_redirects", "timeout")
    } == {"trust_env": False, "follow_redirects": False, "timeout": 1}
