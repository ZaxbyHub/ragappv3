"""Deployment isolation contracts for the embedded General Chat overlay."""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from general_chat import main, readiness, worker

ENDPOINT = "http://donsetch:8081/mcp"
REVISION = "0123456789abcdef0123456789abcdef"
OTHER_REVISION = "fedcba9876543210fedcba9876543210"


def test_auto_policy_is_forwarded_to_the_chat_controller_in_both_deployments():
    root = Path(__file__).resolve().parents[2]
    key = "GENERAL_CHAT_AUTO_POLICY"
    for name in ("docker-compose.general-chat.yml", "docker-compose.general-chat-embedded.yml"):
        services = yaml.safe_load((root / name).read_text(encoding="utf-8"))["services"]
        assert services["general-chat"]["environment"][key] == "${GENERAL_CHAT_AUTO_POLICY:-search-first}", name
        for service, config in services.items():
            if service != "general-chat":
                assert key not in config.get("environment", {}), (name, service)


def test_embedded_overlay_keeps_api_private_and_uses_live_donsetch_config():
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
    assert "general_donsetch:/app/general-donsetch" in app["volumes"]
    assert "general_donsetch:/app/general-donsetch:ro" in worker["volumes"]
    assert "research_socket:/app/research:ro" in app["volumes"]
    assert "research_socket:/app/research:ro" in chat["volumes"]
    assert "parser_socket:/app/parser:ro" in chat["volumes"]
    assert "research_socket:/app/research" in worker["volumes"]
    assert "parser_socket:/app/parser" in services["general-parser"]["volumes"]
    assert "networks" not in app
    assert "general-research" not in chat.get("depends_on", {})
    for name in ("knowledgevault", "general-chat", "general-research"):
        env = services[name]["environment"]
        assert env["GENERAL_CHAT_EMBEDDED"] == "1"
        assert "GENERAL_CHAT_MCP_ENDPOINTS" not in env
        assert "GENERAL_CHAT_APPROVED_MCP_ENDPOINT" not in env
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
    assert "general_donsetch:/app/general-donsetch:ro" not in chat["volumes"]
    assert all(network["internal"] for network in overlay["networks"].values())


@pytest.mark.asyncio
async def test_web_readiness_without_unix_sockets_stays_offline(monkeypatch):
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setattr(readiness, "socket", SimpleNamespace())
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: pytest.fail("unexpected transport")
    )
    assert not await readiness.web_ready(REVISION)
    assert not await readiness.web_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize("models, status", [(["Thinking"], 200), ([], 503)])
async def test_chat_readiness_requires_inherited_mode_without_research(monkeypatch, models, status):
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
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
    ("requested_revision", "expected"),
    [
        pytest.param(REVISION, True, id="matching-revision"),
        pytest.param(OTHER_REVISION, False, id="stale-revision"),
        pytest.param(None, True, id="empty-endpoint-discovers-config"),
    ],
)
@pytest.mark.skipif(
    os.name == "nt" or not hasattr(asyncio, "start_unix_server"),
    reason="Private config socket requires Unix-domain socket support",
)
async def test_web_ready_uses_worker_socket_and_live_config_revision(
    monkeypatch, tmp_path, requested_revision, expected
):
    config_socket_path = tmp_path / "donsetch-config.sock"
    worker_socket_path = "/run/general-research/worker.sock"
    config = {"endpoint": ENDPOINT, "api_key": "private-token", "revision": REVISION}
    config_reads = []

    async def serve_config(_reader, writer):
        config_reads.append(None)
        writer.write(json.dumps(config).encode("utf-8") + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    config_server = await asyncio.start_unix_server(
        serve_config, path=str(config_socket_path)
    )
    monkeypatch.setattr(worker, "PRIVATE_CONFIG_SOCKET", config_socket_path)
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_RESEARCH_SOCKET", worker_socket_path)
    monkeypatch.setattr(readiness, "settings", SimpleNamespace(endpoints=()))
    monkeypatch.setattr(
        worker,
        "_probe_tools",
        lambda *_args, **_kwargs: pytest.fail("readiness must not contact Donsetch"),
    )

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

    try:
        assert await readiness.web_ready(requested_revision) is expected
    finally:
        config_server.close()
        await config_server.wait_closed()
        config_socket_path.unlink(missing_ok=True)
    assert ready_statuses == [204 if expected else 503]
    assert len(config_reads) == 1
    assert socket_transports == [{"uds": worker_socket_path, "trust_env": False}]
    assert {
        key: client_options[0][key]
        for key in ("trust_env", "follow_redirects", "timeout")
    } == {"trust_env": False, "follow_redirects": False, "timeout": 1}
