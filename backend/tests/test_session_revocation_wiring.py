"""Session-revocation wiring tests (issue #1447, plan-critic round-1 additions).

These checks extend the frozen acceptance set for #1447:

- C6  every access-token issuance site binds the token to its real session row
      (kills the four single-edit issuance-omission mutants).
- C8  a warm active-user cache is invalidated by refresh rotation, so the old
      token's revoked session is rejected.
- C9  a warm cache is invalidated by cookie-only logout, so the logged-out
      token is rejected even without jti denial.
- C10 a warm cache is invalidated by expired-session cleanup, so a token bound
      to a cleaned-up session is rejected.

C7 (FR-007 password-epoch + real fingerprint rejection) is an argv over the
existing repo tests and needs no new method here.

Uses the same FastAPI TestClient + dependency-override harness as
test_session_revocation_access_tokens.py.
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


class TestSessionRevocationWiring(unittest.TestCase):
    """Issuance sites bind sid; cache invalidation reaches every mutation."""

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

    def _decode_payload(self, token):
        import jwt as pyjwt

        from app.services.auth_service import get_jwt_config

        secret, algorithm = get_jwt_config()
        return pyjwt.decode(token, secret, algorithms=[algorithm])

    def _current_session_id(self, token):
        listed = self.client.get(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        current, = [s for s in listed.json()["sessions"] if s["is_current"]]
        return current["id"]

    def test_all_issuance_sites_bind_session_id(self):
        """C6: register, login, refresh, change-password and bulk-revoke each bind sid."""
        credentials = {"username": "wiringmember", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token_a = registered.json()["access_token"]
        # Register-issued token must carry the real session row id.
        self.assertEqual(self._decode_payload(token_a).get("sid"), self._current_session_id(token_a))

        # Refresh-rotated token must carry the new session row id.
        refreshed = self.client.post("/api/auth/refresh")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        token_r = refreshed.json()["access_token"]
        self.assertEqual(self._decode_payload(token_r).get("sid"), self._current_session_id(token_r))

        # Change-password-issued token must carry the new session row id.
        changed = self.client.post(
            "/api/auth/change-password",
            json={"current_password": "Password123", "new_password": "Password456"},
            headers={"Authorization": f"Bearer {token_r}"},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        token_c = changed.json()["access_token"]
        self.assertEqual(self._decode_payload(token_c).get("sid"), self._current_session_id(token_c))

        # Bulk-revoke caller's new token must carry the kept session row id.
        revoked = self.client.delete(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token_c}"},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        token_b = revoked.json()["access_token"]
        self.assertEqual(self._decode_payload(token_b).get("sid"), self._current_session_id(token_b))

        # Login-issued token must carry the real session row id (fifth site).
        logged_in = self.client.post(
            "/api/auth/login",
            json={"username": "wiringmember", "password": "Password456"},
        )
        self.assertEqual(logged_in.status_code, 200, logged_in.text)
        token_l = logged_in.json()["access_token"]
        self.assertEqual(self._decode_payload(token_l).get("sid"), self._current_session_id(token_l))

    def test_warm_cache_refresh_preserves_session_stable_sid(self):
        """C8: refresh rotation keeps the session id stable (issue #1447 F-4),
        so the pre-rotation access token stays valid — sibling tabs survive."""
        credentials = {"username": "refreshmember", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token_a = registered.json()["access_token"]

        # Warm the active-user cache with this user's session set.
        warm = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"})
        self.assertEqual(warm.status_code, 200, warm.text)

        # Refresh rotates the refresh hash in place; the session row — and its
        # id, hence the token's sid claim — is preserved.
        refreshed = self.client.post("/api/auth/refresh")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)

        # The pre-rotation token must STILL be accepted: stable sid means the
        # bound session survived rotation (the multi-tab fix).
        old_after = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"})
        self.assertEqual(old_after.status_code, 200, old_after.text)

    def test_rotation_keeps_single_session_for_two_tabs(self):
        """Issue #1447 F-4/F-5: rotation must not spawn a sibling session row,
        so two tabs sharing the account keep working off one stable sid."""
        credentials = {"username": "twotabmember", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token_a = registered.json()["access_token"]

        def session_row_count():
            conn = self.test_pool.get_connection()
            try:
                return conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
            finally:
                self.test_pool.release_connection(conn)

        self.assertEqual(session_row_count(), 1)

        # Tab A rotates. Stable sid keeps the same row instead of INSERT+DELETE.
        refreshed = self.client.post("/api/auth/refresh")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        token_b = refreshed.json()["access_token"]
        self.assertEqual(
            session_row_count(), 1, "rotation must not create a sibling session row"
        )

        # Both tabs' tokens carry the same stable sid and both are accepted.
        self.assertEqual(
            self._decode_payload(token_a).get("sid"),
            self._decode_payload(token_b).get("sid"),
        )
        for token in (token_a, token_b):
            self.assertEqual(
                self.client.get(
                    "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
                ).status_code,
                200,
            )

    def test_warm_cache_logout_invalidates_token(self):
        """C9: cookie-only logout invalidates the cache; token is rejected."""
        credentials = {"username": "logoutmember", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token_a = registered.json()["access_token"]
        refresh_cookie = registered.cookies.get("refresh_token")
        self.assertIsNotNone(refresh_cookie)

        # Warm the cache.
        warm = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"})
        self.assertEqual(warm.status_code, 200, warm.text)

        # Cookie-only logout (no bearer -> no jti denial): deletes the session.
        out = self.client.post(
            "/api/auth/logout", headers={"Cookie": f"refresh_token={refresh_cookie}"}
        )
        self.assertEqual(out.status_code, 200, out.text)

        # The session is deleted and no jti denial applies, so the token must be
        # rejected via the session check (cache invalidation required).
        after = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"})
        self.assertEqual(after.status_code, 401, after.text)

    def test_warm_cache_expired_session_delete_invalidates(self):
        """C10: expired-session cleanup invalidates the cache; token rejected."""
        credentials = {"username": "expiredmember", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token_a = registered.json()["access_token"]

        # Expire the user's only session directly (still present, not yet cleaned).
        conn = self.test_pool.get_connection()
        try:
            conn.execute("UPDATE user_sessions SET expires_at = '2000-01-01 00:00:00'")
            conn.commit()
        finally:
            self.test_pool.release_connection(conn)

        # Warm the cache while the expired session still exists.
        warm = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"})
        self.assertEqual(warm.status_code, 200, warm.text)

        # A fresh login triggers expired-session cleanup (deletes the expired row).
        login2 = self.client.post("/api/auth/login", json=credentials)
        self.assertEqual(login2.status_code, 200, login2.text)

        # The expired session was deleted; its token must be rejected.
        after = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"})
        self.assertEqual(after.status_code, 401, after.text)


if __name__ == "__main__":
    unittest.main()
