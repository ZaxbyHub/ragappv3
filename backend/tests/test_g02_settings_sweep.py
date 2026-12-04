"""Coverage and cleanup checks for the #660 full-app redaction sweep."""

import os
import socket
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import test_issue660_connection_redaction as frozen

from app.config import settings

_REQUIRED_ROUTES = {"/api/settings", "/api/settings/connection"}


def _record_sweep_response(case, path, response, walked, leaks, family):
    """Inspect every JSON body, while counting only successful responses."""
    if path in _REQUIRED_ROUTES:
        case.assertEqual(response.status_code, 200, path)
    try:
        payload = response.json()
    except ValueError:
        if path in _REQUIRED_ROUTES:
            raise
        return

    if response.status_code == 200:
        walked.add(path)
    leaks.extend(
        (path, location, value)
        for location, _needle, value in frozen._find_seed_hits(
            payload, list(family.values())
        )
    )


@contextmanager
def _block_outbound_connections():
    """Permit socketpair's local wakeup socket while denying app connections."""
    original_connect = socket.socket.connect
    original_socketpair = socket.socketpair
    local = threading.local()
    attempts = []

    def socketpair(*args, **kwargs):
        previous = getattr(local, "creating_socketpair", False)
        local.creating_socketpair = True
        try:
            return original_socketpair(*args, **kwargs)
        finally:
            local.creating_socketpair = previous

    def connect(sock, address):
        if getattr(local, "creating_socketpair", False):
            return original_connect(sock, address)
        attempts.append(address)
        raise AssertionError("The sweep attempted an external connection")

    with (
        patch("socket.socketpair", socketpair),
        patch.object(socket.socket, "connect", connect),
    ):
        yield attempts


def _assert_sweep_coverage(testcase, eligible, skipped_fragments, walked):
    for fragment in skipped_fragments:
        testcase.assertTrue(
            any(fragment in path for path in eligible),
            f"Unused sweep exclusion: {fragment}",
        )
    testcase.assertGreaterEqual(len(walked), 14, sorted(walked))
    testcase.assertTrue(
        _REQUIRED_ROUTES <= walked,
        f"Required settings routes were not walked: {sorted(walked)}",
    )


class TestSettingsSweep(frozen._Issue660Harness, unittest.TestCase):
    def test_full_app_sweep_walks_required_json_routes(self):
        from app.limiter import limiter

        limiter.reset()
        self.addCleanup(limiter.reset)
        family = {}
        for field in self._family_fields:
            value = f"i660-sweep-{field}"
            if field.endswith("_url"):
                value = f"http://{value}.invalid:6601"
            family[field] = value
            setattr(settings, field, value)

        schema = self.app.openapi()
        eligible = {
            path
            for path, operations in schema.get("paths", {}).items()
            if "get" in operations and "{" not in path
        }
        walked = set()
        leaks = []
        headers = {"Authorization": f"Bearer {self.tokens['viewer']}"}
        async_client = httpx.AsyncClient

        def offline_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(
                lambda request: httpx.Response(200, json={})
            )
            return async_client(*args, **kwargs)

        with (
            patch("socket.getaddrinfo", side_effect=socket.gaierror("offline")),
            patch("httpx.AsyncClient", side_effect=offline_client),
            _block_outbound_connections() as network_attempts,
        ):
            for path in sorted(eligible):
                if any(fragment in path for fragment in frozen._SWEEP_SKIP_FRAGMENTS):
                    continue
                try:
                    response = self.client.get(path, headers=headers)
                except Exception:
                    if path in _REQUIRED_ROUTES:
                        raise
                    continue
                _record_sweep_response(self, path, response, walked, leaks, family)

        self.assertFalse(network_attempts, "Sweep attempted outbound socket access")
        _assert_sweep_coverage(self, eligible, frozen._SWEEP_SKIP_FRAGMENTS, walked)
        self.assertFalse(leaks, leaks)


class TestSettingsSweepGuards(unittest.TestCase):
    def test_non_success_json_is_scanned_but_not_counted(self):
        walked = set()
        leaks = []
        family = {"api_key": "i660-sweep-api_key"}
        response = httpx.Response(
            403, json={"detail": {"api_key": family["api_key"]}}
        )

        _record_sweep_response(self, "/api/private", response, walked, leaks, family)

        self.assertNotIn("/api/private", walked)
        self.assertTrue(leaks)

    def test_socket_guard_allows_wakeup_pair_and_rejects_connections(self):
        with _block_outbound_connections() as attempts:
            left, right = socket.socketpair()
            left.close()
            right.close()
            with socket.socket() as sock:
                with self.assertRaisesRegex(AssertionError, "external connection"):
                    sock.connect(("127.0.0.1", 1))
        self.assertEqual(attempts, [("127.0.0.1", 1)])

    def test_empty_routes_and_unused_skip_fail_coverage(self):
        with self.assertRaises(AssertionError):
            _assert_sweep_coverage(self, set(), (), set())
        with self.assertRaisesRegex(AssertionError, "Unused sweep exclusion"):
            _assert_sweep_coverage(self, {"/api/settings"}, ("unused-fragment",), set())

    def test_failed_setup_restores_original_state(self):
        from app.main import app
        from app.models.database import _pool_cache, _pool_cache_lock

        original_settings = (
            settings.data_dir,
            settings.users_enabled,
            settings.jwt_secret_key,
        )
        original_env = os.environ.get("ALLOW_LOCAL_SERVICES")
        original_overrides = dict(app.dependency_overrides)
        with _pool_cache_lock:
            original_pools = dict(_pool_cache)
        created_dirs = []
        original_mkdtemp = tempfile.mkdtemp

        def remember_tempdir(*args, **kwargs):
            path = original_mkdtemp(*args, **kwargs)
            created_dirs.append(path)
            return path

        class FailingHarness(frozen._Issue660Harness, unittest.TestCase):
            def runTest(self):
                pass

        with (
            patch("tempfile.mkdtemp", side_effect=remember_tempdir),
            patch("app.models.database.run_migrations", side_effect=RuntimeError("forced")),
        ):
            result = unittest.TestResult()
            FailingHarness().run(result)

        self.assertEqual(len(result.errors), 1)
        self.assertIn("forced", result.errors[0][1])
        self.assertEqual(
            (settings.data_dir, settings.users_enabled, settings.jwt_secret_key),
            original_settings,
        )
        self.assertEqual(os.environ.get("ALLOW_LOCAL_SERVICES"), original_env)
        self.assertEqual(app.dependency_overrides, original_overrides)
        with _pool_cache_lock:
            self.assertEqual(_pool_cache, original_pools)
        self.assertEqual(len(created_dirs), 1)
        self.assertFalse(Path(created_dirs[0]).exists())
