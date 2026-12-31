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
        self.assertEqual(
            b_after.json().get("detail"), "session_revoked", b_after.text
        )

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
        self.assertEqual(
            b_after.json().get("detail"), "session_revoked", b_after.text
        )

        a_after = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token_a}"}
        )
        self.assertEqual(a_after.status_code, 200, a_after.text)

    def test_revoke_all_zero_row_kept_session_rolls_back(self):
        """Issue #1447 F-6 guard: kept-session UPDATE affecting 0 rows rolls back.

        The sibling DELETE is undone and no access token is issued (500), instead
        of silently minting a token bound to a session that vanished mid-rotation.
        """
        credentials, token_a = self._register_device_a()
        # A second session for the same user (the sibling revoke_all must delete).
        logged = self.client.post("/api/auth/login", json=credentials)
        self.assertEqual(logged.status_code, 200, logged.text)

        def session_count():
            conn = self.test_pool.get_connection()
            try:
                return conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
            finally:
                self.test_pool.release_connection(conn)

        self.assertEqual(session_count(), 2)

        from app.api.deps import get_db

        class _ZeroCursor:
            def __init__(self, cur):
                self._cur = cur

            @property
            def rowcount(self):
                return 0

            def __getattr__(self, name):
                return getattr(self._cur, name)

        class _ZeroRowConn:
            def __init__(self, real):
                self._real = real

            def execute(self, sql, *args, **kwargs):
                cur = self._real.execute(sql, *args, **kwargs)
                if "UPDATE user_sessions SET refresh_token_hash" in sql:
                    return _ZeroCursor(cur)
                return cur

            def __getattr__(self, name):
                return getattr(self._real, name)

        def get_zero_db():
            conn = self.test_pool.get_connection()
            try:
                yield _ZeroRowConn(conn)
            finally:
                self.test_pool.release_connection(conn)

        self.app.dependency_overrides[get_db] = get_zero_db

        revoked = self.client.delete(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(revoked.status_code, 500, revoked.text)
        self.assertNotIn("access_token", revoked.json())
        # The sibling DELETE was rolled back: both sessions survive.
        self.assertEqual(session_count(), 2)

    def test_revoke_all_rejects_kept_session_rotated_after_lookup(self):
        """Issue #1447 review R2: a kept session rotated between lookup and the
        kept-row UPDATE is rejected, not silently re-issued.

        The proxy lands a concurrent hash change on the kept session inside the
        request transaction, so the UPDATE's ``refresh_token_hash`` predicate no
        longer matches. With the hash predicate the UPDATE hits zero rows and the
        request 500s; without it the UPDATE would match and return 200.
        """
        credentials, token_a = self._register_device_a()
        logged = self.client.post("/api/auth/login", json=credentials)
        self.assertEqual(logged.status_code, 200, logged.text)

        def session_count():
            conn = self.test_pool.get_connection()
            try:
                return conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
            finally:
                self.test_pool.release_connection(conn)

        self.assertEqual(session_count(), 2)

        from app.api.deps import get_db

        class _RaceConn:
            def __init__(self, real):
                self._real = real

            def execute(self, sql, *args, **kwargs):
                # Inject the race independently of the guard under test: fire on
                # ANY kept-session refresh-hash UPDATE, whether or not it carries
                # the hash predicate. With the predicate (head) the injected hash
                # makes the UPDATE match zero rows -> 500; without it (mutant) the
                # UPDATE still matches by id -> 200, so the test's 500 expectation
                # fails for the right reason.
                if "UPDATE user_sessions SET refresh_token_hash" in sql:
                    kept_id = args[0][2]
                    self._real.execute(
                        "UPDATE user_sessions SET refresh_token_hash = ? WHERE id = ?",
                        ("raced" + "z" * 59, kept_id),
                    )
                return self._real.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._real, name)

        def get_race_db():
            conn = self.test_pool.get_connection()
            try:
                yield _RaceConn(conn)
            finally:
                self.test_pool.release_connection(conn)

        self.app.dependency_overrides[get_db] = get_race_db

        revoked = self.client.delete(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(revoked.status_code, 500, revoked.text)
        self.assertNotIn("access_token", revoked.json())
        # Rollback restored the transaction: both sessions survive.
        self.assertEqual(session_count(), 2)

    def test_login_signer_failure_rolls_back_session(self):
        """Issue #1447 F-7/SC-1: a signing failure during login rolls back the
        session row and login bookkeeping instead of orphaning a durable session."""
        from unittest.mock import patch

        from app.api.routes import auth as auth_routes

        credentials = {"username": "signerfail", "password": "Password123"}
        reg = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(reg.status_code, 200, reg.text)

        def session_count():
            conn = self.test_pool.get_connection()
            try:
                return conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
            finally:
                self.test_pool.release_connection(conn)

        before = session_count()

        with patch.object(
            auth_routes, "create_access_token", side_effect=RuntimeError("signer down")
        ):
            logged = self.client.post("/api/auth/login", json=credentials)

        self.assertEqual(logged.status_code, 500, logged.text)
        # The session INSERT and login bookkeeping were rolled back: no new row.
        self.assertEqual(session_count(), before)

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
