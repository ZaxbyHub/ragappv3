"""Behavioral checks for the remaining settings route hardening in #673."""

import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError
from test_settings_probe_and_api_key import _SettingsRouteHarness

from app.api.routes.settings import _CuratorTestBody
from app.config import settings
from app.limiter import limiter


class TestG02SettingsRouteHardening(_SettingsRouteHarness):
    """Exercise settings validation and limits through the HTTP app."""

    def setUp(self):
        super().setUp()
        limiter.reset()
        self.addCleanup(limiter.reset)

    def _fake_async_client(self, *, response_json=None):
        response = MagicMock()
        response.status_code = 200
        response.text = ""
        response.json.return_value = response_json or {
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "data": [{"embedding": [0.0]}],
        }
        response.raise_for_status = MagicMock()

        client = AsyncMock()
        client.get = AsyncMock(return_value=response)
        client.post = AsyncMock(return_value=response)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        return MagicMock(return_value=client)

    def test_persisted_api_keys_reject_control_chars_and_oversize(self):
        common = {
            "ollama_chat_url": "http://localhost:11434",
            "chat_model": "test-model",
        }
        with patch.dict(os.environ, {"ALLOW_LOCAL_SERVICES": "1"}):
            control_char_response = self.client.put(
                "/api/settings",
                json={**common, "chat_api_key": "k\x01k"},
            )
            oversized_response = self.client.put(
                "/api/settings",
                json={**common, "instant_api_key": "k" * 4097},
            )

        rejected_count = sum(
            response.status_code == 422
            for response in (control_char_response, oversized_response)
        )
        self.assertEqual(rejected_count, 2)

    def test_curator_test_body_docstring_matches_validation(self):
        rejected_count = 0
        for values in ({"url": "ftp://h/x"}, {"model": "m\x01"}):
            try:
                _CuratorTestBody(**values)
            except ValidationError:
                rejected_count += 1

        consistent = (
            "mirror" not in (_CuratorTestBody.__doc__ or "")
            or rejected_count == 2
        )
        self.assertIs(consistent, True)

    def test_outbound_settings_routes_are_rate_limited(self):
        limiter.reset()
        request_count = int((settings.admin_rate_limit or "10/minute").split("/")[0])
        routes_with_429 = 0
        with (
            patch.object(settings, "ollama_embedding_url", "http://localhost:11434"),
            patch.object(settings, "ollama_chat_url", "http://localhost:11434"),
            patch.object(settings, "reranker_url", ""),
            patch.dict(
                os.environ,
                {"ALLOW_LOCAL_SERVICES": "1", "ALLOW_LOCAL_CURATOR": "1"},
            ),
            patch(
                "app.api.routes.settings.httpx.AsyncClient",
                new=self._fake_async_client(),
            ),
        ):
            connection_responses = [
                self.client.get("/api/settings/connection")
                for _ in range(request_count + 1)
            ]
            curator_responses = [
                self.client.post(
                    "/api/settings/curator/test",
                    json={"url": "http://localhost:11434", "model": "test-model"},
                )
                for _ in range(request_count + 1)
            ]

        for responses in (connection_responses, curator_responses):
            routes_with_429 += any(
                response.status_code == 429 for response in responses
            )
        self.assertEqual(routes_with_429, 2)

    @patch.dict(os.environ, {"ALLOW_LOCAL_CURATOR": "1"})
    def test_curator_test_empty_reply_is_not_ok(self):
        fake_client = self._fake_async_client(
            response_json={"choices": [{"message": {"content": ""}}]}
        )
        with patch(
            "app.api.routes.settings.httpx.AsyncClient", new=fake_client
        ):
            response = self.client.post(
                "/api/settings/curator/test",
                json={
                    "url": "http://localhost:11434",
                    "model": "test-model",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIs(response.json()["ok"], False)

    @patch.dict(os.environ, {"ALLOW_LOCAL_SERVICES": "1"})
    def test_whitespace_reranker_url_takes_local_fallback(self):
        with patch(
            "app.api.routes.settings.httpx.AsyncClient",
            new=self._fake_async_client(),
        ), patch.object(
            settings, "ollama_embedding_url", "http://localhost:11434"
        ), patch.object(settings, "ollama_chat_url", "http://localhost:11434"), patch.object(
            settings, "reranker_url", "   "
        ):
            response = self.client.get("/api/settings/connection")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["reranker"]["status"], "local")


if __name__ == "__main__":
    unittest.main()
