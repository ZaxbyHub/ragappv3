"""Session-revocation structural guardrail (issue #1447, Phase 4.2 sweep).

C13 (DISCRIMINATING): proves post-commit cache invalidation FIRES at each
user_sessions mutation site the fix wires — not merely that an
``invalidate_active_user_cache`` call exists in source. Each mutation is driven
through the real route with ``invalidate_active_user_cache`` patched (both the
``app.api.deps`` name the local imports fetch and the ``app.api.routes.auth``
module binding the top-level sites use) to record calls; the guard asserts the
recorded call for that site.

RED at base: the seven new mutation sites (register, login, refresh rotation,
refresh expiry, logout, revoke_session, revoke_all) had no invalidation, so the
recorder stays empty and the guard fails. GREEN after the fix: every site
records its invalidation.

This is the structural half of the plan's guardrail (07-approved-plan.md
"Guardrail"); the behavioral half is the frozen C1/C2/C8/C9/C10/C12 family,
which proves the bound token is actually rejected after each mutation.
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

from app.api import deps as deps_mod
from app.api.routes import auth as auth_mod
from app.config import settings
from app.models.database import SQLiteConnectionPool, init_db, run_migrations


class _RecordingConn:
    """Delegating sqlite3 connection proxy that records every transaction end
    (``commit()`` or an inline ``execute("COMMIT")``) onto the test's ordered
    event log, so the guardrail can assert each invalidation follows its
    commit. All other attributes delegate to the real connection."""

    def __init__(self, real, test) -> None:  # noqa: ANN001
        self._real = real
        self._test = test

    def commit(self) -> None:
        self._real.commit()
        self._test.events.append(("commit",))

    def execute(self, sql, *args, **kwargs):  # noqa: ANN001, ANN202, ANN003
        cursor = self._real.execute(sql, *args, **kwargs)
        if str(sql).strip().rstrip(";").upper() == "COMMIT":
            self._test.events.append(("commit",))
        return cursor

    def __getattr__(self, name):  # noqa: ANN001
        return getattr(self._real, name)


class TestSessionRevocationGuardrail(unittest.TestCase):
    """Invalidation fires at every mutation site the fix wires."""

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
            conn = _RecordingConn(self.test_pool.get_connection(), self)
            try:
                yield conn
            finally:
                self.test_pool.release_connection(conn._real)

        main_app.dependency_overrides[get_db] = get_test_db
        main_app.dependency_overrides[csrf_protect] = lambda: "test-csrf-token"
        main_app.state.csrf_manager = TestCSRFManager()

        self.client = TestClient(main_app)
        self.app = main_app

        # Patch both import surfaces so every site's call is recorded, and keep
        # an ordered event log (commits + invalidations) so the guardrail can
        # assert the invalidation follows the commit (post-commit ordering).
        self.calls: list[tuple[int, bool]] = []
        self.events: list[tuple] = []

        def _record(user_id, *, revoke_grants: bool = True):
            self.calls.append((int(user_id), bool(revoke_grants)))
            self.events.append(("invalidate", int(user_id), bool(revoke_grants)))

        self._saved_deps = deps_mod.invalidate_active_user_cache
        self._saved_auth = auth_mod.invalidate_active_user_cache
        deps_mod.invalidate_active_user_cache = _record
        auth_mod.invalidate_active_user_cache = _record

    def tearDown(self):
        deps_mod.invalidate_active_user_cache = self._saved_deps
        auth_mod.invalidate_active_user_cache = self._saved_auth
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

    def _register(self, username):
        r = self.client.post(
            "/api/auth/register",
            json={"username": username, "password": "Password123"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _assert_post_commit(self, uid, msg):
        """The invalidation for uid must have fired AND follow a commit — the
        post-commit ordering invariant. A mutant that moves the invalidation
        before its commit fails the ordering half."""
        inv = [i for i, e in enumerate(self.events)
               if e[0] == "invalidate" and e[1] == uid]
        self.assertTrue(inv, msg)
        commits = [i for i, e in enumerate(self.events) if e[0] == "commit"]
        self.assertTrue(
            commits and commits[0] < inv[0],
            f"{msg} — invalidation must follow the commit (post-commit ordering)",
        )

    def test_invalidation_fires_at_each_mutation_site(self):
        """C13: register, login, refresh rotation, refresh expiry, logout,
        revoke_session and revoke_all each record a post-commit cache
        invalidation."""
        # register
        reg = self._register("guardreg")
        self._assert_post_commit(reg["user"]["id"], "register must invalidate")
        self.calls.clear()
        self.events.clear()

        # login
        li = self.client.post(
            "/api/auth/login",
            json={"username": "guardreg", "password": "Password123"},
        )
        self.assertEqual(li.status_code, 200, li.text)
        self._assert_post_commit(reg["user"]["id"], "login must invalidate")
        self.calls.clear()
        self.events.clear()

        # refresh rotation (valid cookie from the login above)
        refresh_cookie = li.cookies.get("refresh_token")
        rf = self.client.post(
            "/api/auth/refresh", cookies={"refresh_token": refresh_cookie}
        )
        self.assertEqual(rf.status_code, 200, rf.text)
        self._assert_post_commit(reg["user"]["id"], "refresh rotation must invalidate")
        # Grant-preserving rotation (issue #1447 F-10): the refresh site invalidates
        # WITHOUT revoking grants — rotating a token must not drop vault grants.
        rot_calls = [c for c in self.calls if c[0] == reg["user"]["id"]]
        self.assertTrue(rot_calls, "refresh rotation must record an invalidation")
        self.assertTrue(
            all(rg is False for _, rg in rot_calls),
            f"refresh rotation must invalidate with revoke_grants=False, got {rot_calls}",
        )
        self.calls.clear()
        self.events.clear()
        rotated_cookie = rf.cookies.get("refresh_token")

        # refresh expiry: expire the rotated session, then refresh
        conn = self.test_pool.get_connection()
        try:
            conn.execute(
                "UPDATE user_sessions SET expires_at = ? WHERE user_id = ?",
                ("2000-01-01T00:00:00+00:00", reg["user"]["id"]),
            )
            conn.commit()
        finally:
            self.test_pool.release_connection(conn)
        rx = self.client.post(
            "/api/auth/refresh", cookies={"refresh_token": rotated_cookie}
        )
        self.assertEqual(rx.status_code, 401, rx.text)
        self._assert_post_commit(reg["user"]["id"], "refresh expiry must invalidate")
        self.calls.clear()
        self.events.clear()

        # logout: re-login to get a fresh cookie, then log out
        li2 = self.client.post(
            "/api/auth/login",
            json={"username": "guardreg", "password": "Password123"},
        )
        self.assertEqual(li2.status_code, 200, li2.text)
        self.calls.clear()
        self.events.clear()  # isolate: drop the login's events
        lo = self.client.post(
            "/api/auth/logout",
            cookies={"refresh_token": li2.cookies.get("refresh_token")},
        )
        self.assertEqual(lo.status_code, 200, lo.text)
        self._assert_post_commit(reg["user"]["id"], "logout must invalidate")
        self.calls.clear()
        self.events.clear()

        # revoke_session: fresh user, log in, list sessions, revoke one
        rv_user = self._register("guardrv1")
        li3 = self.client.post(
            "/api/auth/login",
            json={"username": "guardrv1", "password": "Password123"},
        )
        self.assertEqual(li3.status_code, 200, li3.text)
        token3 = li3.json()["access_token"]
        listed = self.client.get(
            "/api/auth/refresh/sessions",
            headers={"Authorization": f"Bearer {token3}"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        target = listed.json()["sessions"][0]["id"]
        self.calls.clear()
        self.events.clear()  # isolate: drop setup events
        rv = self.client.delete(
            f"/api/auth/sessions/{target}",
            headers={"Authorization": f"Bearer {token3}"},
        )
        self.assertIn(rv.status_code, (200, 204), rv.text)
        self._assert_post_commit(rv_user["user"]["id"], "revoke_session must invalidate")
        self.calls.clear()
        self.events.clear()

        # revoke_all: fresh user, log in, revoke all
        ra_user = self._register("guardrv2")
        li4 = self.client.post(
            "/api/auth/login",
            json={"username": "guardrv2", "password": "Password123"},
        )
        self.assertEqual(li4.status_code, 200, li4.text)
        token4 = li4.json()["access_token"]
        self.calls.clear()
        self.events.clear()  # isolate: drop setup events
        ra = self.client.delete(
            "/api/auth/sessions",
            headers={"Authorization": f"Bearer {token4}"},
            cookies={"refresh_token": li4.cookies.get("refresh_token")},
        )
        self.assertIn(ra.status_code, (200, 204), ra.text)
        self._assert_post_commit(ra_user["user"]["id"], "revoke_all must invalidate")


if __name__ == "__main__":
    unittest.main()
