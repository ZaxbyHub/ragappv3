"""Carry-proof tests for issue #1447 Phase 4.5 (PC-9).

PC-9 (CARRY 4.5): the conditional cache design must fetch session ids
independently of TTL and lazily populate them when a sid-bearing request hits a
cache entry created without session metadata, avoiding both false rejection and
fail-open behavior.

test_legacy_warmed_cache_lazily_populates_session_ids: a cache entry stripped of
session_ids (a legacy/ pre-population entry) is lazily repopulated on the next
sid-bearing request — the session is accepted while it exists and rejected once
revoked. Kills a fail-open (never re-check) or false-reject (stale empty set)
regression.

test_zero_ttl_enforces_session_revocation: with caching disabled (ttl=0) the
session-bound token is still rejected after its session is revoked, proving
enforcement does not depend on the cache.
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


class TestSessionRevocationCarry(unittest.TestCase):
    """PC-9: lazy session-id population and zero-TTL enforcement."""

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

    # -- PC-9: legacy-warmed cache entry lazily repopulates session_ids ----

    def test_legacy_warmed_cache_lazily_populates_session_ids(self):
        """A cache entry stripped of session_ids is lazily repopulated: the
        session is accepted while it exists and rejected once revoked."""
        from app.api import deps as deps_mod

        credentials = {"username": "carrylag", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token = registered.json()["access_token"]
        user_id = registered.json()["user"]["id"]

        # Warm the cache for this user (entry now carries session_ids).
        warm = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(warm.status_code, 200, warm.text)

        # Simulate a legacy/ pre-population cache entry: strip session_ids so
        # the next sid-bearing request must lazily repopulate them.
        cache_key = deps_mod._build_active_user_cache_key(user_id)
        entry = deps_mod._ACTIVE_USER_CACHE.get(cache_key)
        self.assertIsNotNone(entry, "cache must be warm for this test")
        entry[0].pop("session_ids", None)

        # The session still exists: the lazy repopulation must accept it.
        after = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(after.status_code, 200, after.text)

        # Revoke the session; the same token must now be rejected.
        listed = self.client.get(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        target = listed.json()["sessions"][0]["id"]
        rv = self.client.delete(
            f"/api/auth/sessions/{target}",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertIn(rv.status_code, (200, 204), rv.text)

        revoked = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(revoked.status_code, 401, revoked.text)

    # -- PC-9: enforcement works with caching disabled (ttl=0) -------------

    def test_zero_ttl_enforces_session_revocation(self):
        """With caching disabled the session-bound token is still rejected
        after its session is revoked — enforcement does not depend on cache."""
        settings.active_user_cache_ttl_seconds = 0

        credentials = {"username": "carryttl0", "password": "Password123"}
        registered = self.client.post("/api/auth/register", json=credentials)
        self.assertEqual(registered.status_code, 200, registered.text)
        token = registered.json()["access_token"]

        ok = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(ok.status_code, 200, ok.text)

        listed = self.client.get(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        target = listed.json()["sessions"][0]["id"]
        rv = self.client.delete(
            f"/api/auth/sessions/{target}",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertIn(rv.status_code, (200, 204), rv.text)

        revoked = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(revoked.status_code, 401, revoked.text)


class TestSessionRevocationCarryPC7(unittest.TestCase):
    """PC-7: cache invalidation survives a cancellation delivered exactly at the
    commit boundary. The invalidate call sits INSIDE the drained unit, so the
    cancellation is absorbed until the unit (invalidate + grants + audit)
    completes and is only then re-raised — the cache cannot be left stale by a
    cancellation landing at the commit await. Asserts the invalidate call fires
    for each route-level mutation site despite the cancellation (the audit-row
    half of this invariant is covered by test_auth_commit_boundary_family; the
    refresh-rotation / refresh-expiry sites are covered by C13's post-commit
    ordering assertion plus the same drained-unit placement)."""

    def _drive_cancel(self, call, tmp_name, seed=None):
        """Drive `call(conn)` under a cancellation armed at the first commit,
        with the active-user invalidation patched to record calls. `seed(world)`
        (optional) runs on the driven world before the route. The temporary
        database directory has an owned cleanup lifecycle: it is removed on the
        success path, the execution path, and the setup-failure path alike."""
        import shutil
        import tempfile
        from pathlib import Path

        from test_auth_commit_boundary_family import _AuthWorld, _drive

        from app.api.routes import auth as auth_mod

        calls = []
        saved = auth_mod.invalidate_active_user_cache
        from app.api import deps as deps_mod
        saved_deps = deps_mod.invalidate_active_user_cache

        def recorder(uid, **kw):
            calls.append(int(uid))

        auth_mod.invalidate_active_user_cache = recorder
        deps_mod.invalidate_active_user_cache = recorder
        tmp = None
        try:
            tmp = Path(tempfile.mkdtemp())
            world = _AuthWorld(tmp, tmp_name)
            try:
                if seed is not None:
                    seed(world)
                outcome, state = _drive(world, call)
                return outcome, state, calls
            finally:
                world.close()
        finally:
            # Restore the global patches for EVERY setup outcome, including a
            # tempfile.mkdtemp() failure (tmp stays None, so no rmtree runs).
            auth_mod.invalidate_active_user_cache = saved
            deps_mod.invalidate_active_user_cache = saved_deps
            # Make a failed cleanup observable rather than silently accepted:
            # remove the owned directory, then verify it is absent.
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
                if tmp.exists():
                    raise AssertionError(f"temp dir not removed: {tmp}")

    def test_register_cancel_at_commit_invalidates_cache(self):
        from starlette.responses import Response
        from test_auth_commit_boundary_family import (
            _GOOD_PASSWORD,
            RegisterRequest,
            _request_for,
            register,
        )
        outcome, state, calls = self._drive_cancel(
            lambda conn: register(
                _request_for("POST", "/api/auth/register"), Response(),
                RegisterRequest(username="newuser", password=_GOOD_PASSWORD),
                db=conn, _csrf_token="t",
            ),
            "pc7-register.db",
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertTrue(calls, "cache invalidation must fire despite cancellation")

    def test_login_cancel_at_commit_invalidates_cache(self):
        from starlette.responses import Response
        from test_auth_commit_boundary_family import (
            _GOOD_PASSWORD,
            OWNER_ID,
            LoginRequest,
            _request_for,
            login,
        )
        outcome, state, calls = self._drive_cancel(
            lambda conn: login(
                _request_for("POST", "/api/auth/login"), Response(),
                LoginRequest(username="root", password=_GOOD_PASSWORD),
                db=conn, _csrf_token="t",
            ),
            "pc7-login.db",
            seed=lambda w: w.seed_users((OWNER_ID, "root")),
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertIn(OWNER_ID, calls, "cache invalidation must fire despite cancellation")

    def test_logout_cancel_at_commit_invalidates_cache(self):
        from starlette.responses import Response
        from test_auth_commit_boundary_family import OWNER_ID, _request_for, logout
        token = "pc7-logout-token"
        outcome, state, calls = self._drive_cancel(
            lambda conn: logout(
                _request_for("POST", "/api/auth/logout"), Response(),
                authorization=None, refresh_token=token,
                db=conn, _csrf_token="t",
            ),
            "pc7-logout.db",
            seed=lambda w: (w.seed_users((OWNER_ID, "root")),
                            w.seed_session(OWNER_ID, token)),
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertIn(OWNER_ID, calls, "cache invalidation must fire despite cancellation")

    def test_change_password_cancel_at_commit_invalidates_cache(self):
        from starlette.responses import Response
        from test_auth_commit_boundary_family import (
            _GOOD_PASSWORD,
            _SUPERADMIN,
            OWNER_ID,
            ChangePasswordRequest,
            _request_for,
            change_password,
        )
        outcome, state, calls = self._drive_cancel(
            lambda conn: change_password(
                _request_for("POST", "/api/auth/change-password"),
                ChangePasswordRequest(current_password=_GOOD_PASSWORD,
                                      new_password="NewPassword456"),
                Response(), user=dict(_SUPERADMIN),
                db=conn, _csrf_token="t",
            ),
            "pc7-pw.db",
            seed=lambda w: w.seed_users((OWNER_ID, "root")),
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertIn(OWNER_ID, calls, "cache invalidation must fire despite cancellation")

    def test_revoke_session_cancel_at_commit_invalidates_cache(self):
        from test_auth_commit_boundary_family import _SUPERADMIN, OWNER_ID, _request_for

        from app.api.routes import auth as auth_mod
        req = _request_for("DELETE", "/api/auth/sessions/61")
        outcome, state, calls = self._drive_cancel(
            lambda conn: auth_mod.revoke_session(
                61, req, user=dict(_SUPERADMIN), db=conn, _csrf_token="t"),
            "pc7-revoke.db",
            seed=lambda w: (w.seed_users((OWNER_ID, "root")),
                            w.seed_session(OWNER_ID, "pc7-revoke-token", session_id=61)),
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertIn(OWNER_ID, calls, "cache invalidation must fire despite cancellation")

    def test_revoke_all_cancel_at_commit_invalidates_cache(self):
        from starlette.responses import Response
        from test_auth_commit_boundary_family import _SUPERADMIN, OWNER_ID, _request_for

        from app.api.routes import auth as auth_mod
        req = _request_for("DELETE", "/api/auth/sessions",
                           cookies={"refresh_token": "pc7-rev-all-current"})
        outcome, state, calls = self._drive_cancel(
            lambda conn: auth_mod.revoke_all_sessions(
                Response(), req, user=dict(_SUPERADMIN), db=conn, _csrf_token="t"),
            "pc7-revoke-all.db",
            seed=lambda w: (w.seed_users((OWNER_ID, "root")),
                            w.seed_session(OWNER_ID, "pc7-rev-all-current", session_id=71)),
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertIn(OWNER_ID, calls, "cache invalidation must fire despite cancellation")

    def test_refresh_rotation_cancel_at_commit_invalidates_cache(self):
        from starlette.responses import Response
        from test_auth_commit_boundary_family import OWNER_ID, _request_for

        from app.api.routes import auth as auth_mod
        token = "pc7-refresh-rot-token"
        outcome, state, calls = self._drive_cancel(
            lambda conn: auth_mod.refresh(
                _request_for("POST", "/api/auth/refresh"), Response(),
                refresh_token=token, db=conn, _csrf_token="t",
            ),
            "pc7-refresh-rot.db",
            seed=lambda w: (w.seed_users((OWNER_ID, "root")),
                            w.seed_session(OWNER_ID, token, session_id=81)),
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertIn(OWNER_ID, calls, "cache invalidation must fire despite cancellation")

    def test_refresh_expiry_cancel_at_commit_invalidates_cache(self):
        from starlette.responses import Response
        from test_auth_commit_boundary_family import OWNER_ID, _request_for

        from app.api.routes import auth as auth_mod
        token = "pc7-refresh-exp-token"
        def seed_expired(w):
            w.seed_users((OWNER_ID, "root"))
            w.seed_session(OWNER_ID, token, session_id=82)
            w.real_conn.execute(
                "UPDATE user_sessions SET expires_at = '2000-01-01T00:00:00+00:00' "
                "WHERE user_id = ?", (OWNER_ID,))
            w.real_conn.commit()
        outcome, state, calls = self._drive_cancel(
            lambda conn: auth_mod.refresh(
                _request_for("POST", "/api/auth/refresh"), Response(),
                refresh_token=token, db=conn, _csrf_token="t",
            ),
            "pc7-refresh-exp.db",
            seed=seed_expired,
        )
        self.assertTrue(state["fired"], "commit hook must have fired")
        self.assertEqual(outcome, "cancelled", f"route must unwind cancelled (got {outcome!r})")
        self.assertIn(OWNER_ID, calls, "cache invalidation must fire despite cancellation")


if __name__ == "__main__":
    unittest.main()
