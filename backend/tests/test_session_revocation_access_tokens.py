"""Session-revocation access-token tests (issue #1447).

Signed-out devices must lose API access immediately: a revoked session's
existing access token is rejected with 401 on its next authenticated
request, while the calling device's token keeps working.

Uses the same FastAPI TestClient + dependency-override harness as
test_auth_routes.py.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import lancedb
except ImportError:
    import types

    sys.modules["lancedb"] = types.ModuleType("lancedb")

try:
    import pyarrow
except ImportError:
    import types

    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

try:
    from unstructured.partition.auto import partition
except ImportError:
    import types

    _unstructured = types.ModuleType("unstructured")
    _unstructured.__path__ = []
    _unstructured.partition = types.ModuleType("unstructured.partition")
    _unstructured.partition.auto = types.ModuleType("unstructured.partition.auto")
    _unstructured.partition.auto.partition = lambda *args, **kwargs: []
    _unstructured.chunking = types.ModuleType("unstructured.chunking")
    _unstructured.chunking.title = types.ModuleType("unstructured.chunking.title")
    _unstructured.chunking.title.chunk_by_title = lambda *args, **kwargs: []
    _unstructured.documents = types.ModuleType("unstructured.documents")
    _unstructured.documents.elements = types.ModuleType(
        "unstructured.documents.elements"
    )
    _unstructured.documents.elements.Element = type("Element", (), {})
    sys.modules["unstructured"] = _unstructured
    sys.modules["unstructured.partition"] = _unstructured.partition
    sys.modules["unstructured.partition.auto"] = _unstructured.partition.auto
    sys.modules["unstructured.chunking"] = _unstructured.chunking
    sys.modules["unstructured.chunking.title"] = _unstructured.chunking.title
    sys.modules["unstructured.documents"] = _unstructured.documents
    sys.modules["unstructured.documents.elements"] = _unstructured.documents.elements

from fastapi.testclient import TestClient

from app.config import settings
from app.models.database import SQLiteConnectionPool, init_db, run_migrations


class TestSessionRevocationAccessTokens(unittest.TestCase):
    """Access tokens of revoked sessions are rejected immediately."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")

        init_db(self.db_path)
        run_migrations(self.db_path)

        self._original_jwt_secret = settings.jwt_secret_key
        self._original_users_enabled = settings.users_enabled
        self._original_app_root_path = settings.app_root_path

        settings.jwt_secret_key = "test-secret-key-for-testing-at-least-32-chars-long"
        settings.users_enabled = True
        settings.app_root_path = ""

        self.test_pool = SQLiteConnectionPool(self.db_path, max_size=5)

        from app.api.deps import get_db
        from app.main import app as main_app
        from app.security import csrf_protect

        class TestCSRFManager:
            def generate_token(self):
                return "test-csrf-token"

            def validate_token(self, token):
                return token == "test-csrf-token"

        def get_test_db():
            conn = self.test_pool.get_connection()
            try:
                yield conn
            finally:
                self.test_pool.release_connection(conn)

        main_app.dependency_overrides[get_db] = get_test_db
        main_app.dependency_overrides[csrf_protect] = lambda: "test-csrf-token"
        main_app.state.csrf_manager = TestCSRFManager()

        self.client = TestClient(main_app)
        self.app = main_app

    def tearDown(self):
        settings.jwt_secret_key = self._original_jwt_secret
        settings.users_enabled = self._original_users_enabled
        settings.app_root_path = self._original_app_root_path

        self.app.dependency_overrides.clear()
        self.test_pool.close_all()

        import shutil

        try:
            shutil.rmtree(self.temp_dir)
        except Exception:
            pass

    def _register_device_a(self, username="revokemember"):
        credentials = {"username": username, "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        return credentials, registered.json()["access_token"]

    def _login_device_b(self, credentials):
        other_browser = TestClient(self.app)
        self.addCleanup(other_browser.close)
        other_login = other_browser.post("/api/auth/login", json=credentials)
        self.assertEqual(other_login.status_code, 200, other_login.text)
        return other_browser, other_login.json()["access_token"]

    def test_bulk_revoke_invalidates_other_device_access_token(self):
        """AC1: Sign Out Other Devices rejects other devices' access tokens."""
        credentials, token_a = self._register_device_a()
        device_b, token_b = self._login_device_b(credentials)

        # Device A revokes all other sessions (A holds the refresh cookie;
        # the cookie path is /api/auth/refresh, so the working bulk route is
        # the /api/auth/refresh/sessions alias from #1446).
        revoked = self.client.delete(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        token_a_new = revoked.json()["access_token"]

        # Device B's EXISTING access token must now be rejected.
        b_after = device_b.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_b}"}
        )
        self.assertEqual(b_after.status_code, 401, b_after.text)

        # Device A's new access token keeps working.
        a_after = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_a_new}"}
        )
        self.assertEqual(a_after.status_code, 200, a_after.text)

    def test_single_revoke_invalidates_revoked_session_access_token(self):
        """AC2: per-session revoke rejects that session's access token."""
        credentials, token_a = self._register_device_a()
        device_b, token_b = self._login_device_b(credentials)

        listed = self.client.get(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        sessions = listed.json()["sessions"]
        self.assertEqual(len(sessions), 2)
        b_session, = [s for s in sessions if not s["is_current"]]

        revoked = self.client.delete(
            f"/api/auth/sessions/{b_session['id']}",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(revoked.status_code, 204, revoked.text)

        b_after = device_b.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_b}"}
        )
        self.assertEqual(b_after.status_code, 401, b_after.text)

        a_after = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_a}"}
        )
        self.assertEqual(a_after.status_code, 200, a_after.text)

    def test_legacy_token_without_sid_still_accepted(self):
        """AC4: a token with no sid claim (pre-deploy) is not rejected."""
        from app.services.auth_service import create_access_token

        credentials, token_a = self._register_device_a()
        # Mint a legacy-style token: same claims minus any session binding.
        import base64
        import hashlib
        import json
        import time

        from app.services.auth_service import get_jwt_config

        secret, algorithm = get_jwt_config()
        import jwt as pyjwt

        now = int(time.time())
        legacy = pyjwt.encode(
            {
                "sub": "1",
                "username": credentials["username"],
                "role": "superadmin",
                "exp": now + 900,
                "type": "access",
                "iat": now,
                "jti": "legacy-jti-no-sid",
            },
            secret,
            algorithm=algorithm,
        )
        resp = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {legacy}"}
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_refresh_rotation_new_token_works(self):
        """AC5: after rotation the new access token authenticates."""
        credentials, token_a = self._register_device_a()
        refreshed = self.client.post("/api/auth/refresh")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        token_a2 = refreshed.json()["access_token"]
        resp = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_a2}"}
        )
        self.assertEqual(resp.status_code, 200, resp.text)


if __name__ == "__main__":
    unittest.main()
