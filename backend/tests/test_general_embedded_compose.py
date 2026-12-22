"""Deployment isolation contracts for the embedded General Chat overlay."""

from pathlib import Path

import yaml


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
    assert "networks" not in app
    assert "general-research" not in chat.get("depends_on", {})
    assert "${GENERAL_CHAT_POLICY_DIRECTORY:-general_policy}:/app/general-policy:ro" in worker["volumes"]
    for name in ("knowledgevault", "general-chat", "general-research"):
        env = services[name]["environment"]
        assert env["GENERAL_CHAT_EMBEDDED"] == "1"
        assert env["GENERAL_CHAT_MCP_ENDPOINTS"] == "${GENERAL_CHAT_MCP_ENDPOINTS:-}"
        assert env["GENERAL_CHAT_APPROVED_MCP_ENDPOINT"] == "${GENERAL_CHAT_APPROVED_MCP_ENDPOINT:-}"
    assert services["general-parser"]["network_mode"] == "none"
    assert chat["networks"] == ["general_inference"]
    assert worker["networks"] == ["general_research"]
    assert all(network["internal"] for network in overlay["networks"].values())
