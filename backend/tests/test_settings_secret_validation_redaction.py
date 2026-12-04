"""Validation errors must not echo write-only settings secrets."""

import sys
from pathlib import Path

# Match the existing settings route test import pattern.
sys.path.insert(0, str(Path(__file__).parent))

from test_settings_probe_and_api_key import _SettingsRouteHarness


class TestSettingsSecretValidationRedaction(_SettingsRouteHarness):
    """Keep invalid credential values out of HTTP validation responses."""

    def _assert_secret_not_echoed(self, response, field, marker):
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn(marker, response.text)
        errors = response.json()["detail"]
        self.assertEqual([error["loc"] for error in errors], [["body", field]])
        self.assertNotIn("input", errors[0])

    def test_chat_api_key_control_character_is_not_echoed(self):
        secret = "chat-secret-do-not-echo\x01"
        response = self.client.put(
            "/api/settings",
            json={"chat_api_key": secret},
        )

        self._assert_secret_not_echoed(response, "chat_api_key", "chat-secret-do-not-echo")

    def test_instant_api_key_length_error_does_not_echo_secret(self):
        secret = "instant-secret-do-not-echo-" + ("x" * 4097)
        response = self.client.put(
            "/api/settings",
            json={"instant_api_key": secret},
        )

        self._assert_secret_not_echoed(response, "instant_api_key", "instant-secret-do-not-echo")

    def test_probe_api_key_control_character_is_not_echoed(self):
        secret = "probe-secret-do-not-echo\x01"
        response = self.client.post(
            "/api/settings/probe",
            json={
                "target": "thinking",
                "base_url": "http://localhost:11434",
                "model": "wizard-model",
                "api_key": secret,
            },
        )

        self._assert_secret_not_echoed(response, "api_key", "probe-secret-do-not-echo")

    def test_probe_api_key_length_error_does_not_echo_secret(self):
        secret = "probe-secret-do-not-echo-" + ("x" * 4097)
        response = self.client.post(
            "/api/settings/probe",
            json={
                "target": "thinking",
                "base_url": "http://localhost:11434",
                "model": "wizard-model",
                "api_key": secret,
            },
        )

        self._assert_secret_not_echoed(response, "api_key", "probe-secret-do-not-echo")
