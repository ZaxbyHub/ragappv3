"""Session-revocation invalidation-path tests (issue #1447, plan-critic round-2 additions).

C11 (PRESERVING): a warm active-user cache must not false-reject a freshly logged-in
session. Device A warms the cache; device B logs in (new user_sessions row); B's token
must authenticate. Kills the "login session INSERT not invalidated -> stale cached
session_ids reject the new sid" omission.

C12 (DISCRIMINATING): refresh-expiry deletion must invalidate the cache. A session is
expired, refresh triggers _delete_expired_session_db, and the bound access token must
be rejected. Kills the "refresh-expiry deletion not invalidated" omission.

C8 (frozen elsewhere) already covers successful refresh rotation.

Uses the same FastAPI TestClient + dependency-override harness as
test_session_revocation_wiring.py.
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


class TestSessionRevocationInvalidation(unittest.TestCase):
    """Invalidation covers refresh-expiry and fresh-login session changes."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")

        init_db(self.db_path)
        run_migrations(self.db_path)

        self._original_jwt_secret = settings.jwt_secret_key
        self._original_users_enabled = settings.users_enabled
        self._original_app_root_path = settings.app_root_path
        self._original_ttl = settings.active_user_cache_ttl_seconds

        settings.jwt_secret_key = "test-secret-key-for-testing-at-least-32-chars-long"
        settings.users_enabled = True
        settings.app_root_path = ""
        settings.active_user_cache_ttl_seconds = 300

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
        settings.active_user_cache_ttl_seconds = self._original_ttl

        self.app.dependency_overrides.clear()
        self.test_pool.close_all()

        import shutil

        try:
            shutil.rmtree(self.temp_dir)
        except Exception:
            pass

    # -- C11: fresh login under a warm cache must not false-reject --------

    def test_warm_cache_fresh_login_token_accepted(self):
        """C11 / AC11: a new session created while another device's cache is
        warm must still authenticate (no false 401 from stale session_ids)."""
        credentials = {"username": "invitavalid", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token_a = registered.json()["access_token"]
        user_id = registered.json()["user"]["id"]

        # Warm the cache for this user.
        warm = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_a}"}
        )
        self.assertEqual(warm.status_code, 200, warm.text)

        # A second login creates a new user_sessions row for the same user.
        logged_in = self.client.post("/api/auth/login", json=credentials)
        self.assertEqual(logged_in.status_code, 200, logged_in.text)
        token_b = logged_in.json()["access_token"]

        # The new session's token must authenticate; a stale cached session
        # set must not reject the brand-new session id.
        after = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_b}"}
        )
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json()["id"], user_id)

    # -- C12: refresh-expiry deletion invalidates the cache ---------------

    def test_warm_cache_refresh_expiry_invalidates_token(self):
        """C12 / AC12: after the expired session is deleted by the refresh
        expiry path, the bound access token is rejected."""
        credentials = {"username": "expinval", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token = registered.json()["access_token"]
        user_id = registered.json()["user"]["id"]

        # Warm the cache.
        warm = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(warm.status_code, 200, warm.text)

        # Expire the session, then present the refresh cookie: the expiry
        # branch deletes the session row and returns 401.
        conn = self.test_pool.get_connection()
        try:
            conn.execute(
                "UPDATE user_sessions SET expires_at = ? WHERE user_id = ?",
                ("2000-01-01T00:00:00+00:00", user_id),
            )
            conn.commit()
        finally:
            self.test_pool.release_connection(conn)

        refreshed = self.client.post("/api/auth/refresh")
        self.assertEqual(refreshed.status_code, 401, refreshed.text)

        # The deleted session's access token must now be rejected.
        after = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(after.status_code, 401, after.text)


if __name__ == "__main__":
    unittest.main()
