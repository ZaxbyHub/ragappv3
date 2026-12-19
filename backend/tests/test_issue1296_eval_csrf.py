"""Issue #1296: the three eval POST routes must enforce csrf_protect.

POST /api/eval/live, /api/eval/heuristic and the deprecated alias
POST /api/eval/ragas authenticate via ``require_admin_role`` (which accepts
the ``access_token`` cookie) but declared no ``csrf_protect`` dependency,
while every other cookie-authenticated mutating route in the app does.
This suite pins both halves of the fix:

- a route-inventory census: every mutating route on the eval router must
  invoke ``csrf_protect`` (transitive dependency walk, the
  ``test_d06_guardrails.py`` pattern extended to the eval router);
- the behavioral handshake: a cookie-authenticated POST without the CSRF
  token pair is rejected 403 with the CSRF error shape, and with the
  double-submit pair is accepted 200.

The discriminating tests (the census, the without-token rejection and the
mismatched-token rejection) are RED at the pre-fix base and GREEN after the
fix. The census discovery guard and the valid-pair acceptance test pass at
both: they guard against a vacuous census and against over-blocking.

Harness notes (deliberate):

- ``CSRF_TEST_POLICY = "manages"`` — this module exercises the REAL CSRF
  validator (no ``dependency_overrides[csrf_protect]`` anywhere), so the
  conftest test bypass must stay off for it.
- Authentication is REAL cookie auth, not an override: an actual
  superadmin is registered and logged in through the public auth routes,
  so the TestClient jar carries the genuine ``access_token`` cookie the
  CSRF gate is meant to complement.
- The register/login legs themselves need the CSRF handshake (they are
  protected mutations), so the pair is transmitted explicitly per request
  and the jar's CSRF cookie is dropped first — the strict
  first-transmitted-value comparison in ``csrf_protect`` would otherwise
  see the jar's rotated value ahead of the explicit pair.
"""

import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Stub missing optional dependencies for CI (mirrors conftest.py /
# test_csrf_integration.py)
try:
    import lancedb  # noqa: F401
except ImportError:
    import types

    sys.modules["lancedb"] = types.ModuleType("lancedb")

try:
    import pyarrow  # noqa: F401
except ImportError:
    import types

    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

try:
    from unstructured.partition.auto import partition  # noqa: F401
except ImportError:
    import types

    _unstructured = types.ModuleType("unstructured")
    _unstructured.__path__ = []
    _unstructured.partition = types.ModuleType("unstructured.partition")
    _unstructured.partition.__path__ = []
    _unstructured.partition.auto = types.ModuleType("unstructured.partition.auto")
    _unstructured.partition.auto.partition = lambda *args, **kwargs: []
    _unstructured.chunking = types.ModuleType("unstructured.chunking")
    _unstructured.chunking.__path__ = []
    _unstructured.chunking.title = types.ModuleType("unstructured.chunking.title")
    _unstructured.chunking.title.chunk_by_title = lambda *args, **kwargs: []
    _unstructured.documents = types.ModuleType("unstructured.documents")
    _unstructured.documents.__path__ = []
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

# Real CSRF enforcement for this module (see module docstring).
CSRF_TEST_POLICY = "manages"

from unittest.mock import AsyncMock, MagicMock  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from app.config import settings  # noqa: E402
from app.models.database import (  # noqa: E402
    SQLiteConnectionPool,
    init_db,
    run_migrations,
)
from app.security import CSRF_COOKIE_NAME, CSRFManager, csrf_protect  # noqa: E402

HEURISTIC_PAYLOAD = {
    "query": "What is machine learning?",
    "answer": "Machine learning is a subset of artificial intelligence.",
    "contexts": [
        "Machine learning algorithms process data.",
        "AI includes machine learning and deep learning.",
    ],
    "ground_truth": "ML is a branch of AI.",
}

LIVE_PAYLOAD = {
    "benchmark": [
        {
            "id": "csrf-live-probe",
            "query": "rank these sources",
            "relevant_ids": ["A", "B"],
        }
    ],
    "top_k": 5,
}

EVAL_POST_PATHS = [
    "/api/eval/heuristic",
    "/api/eval/ragas",
    "/api/eval/live",
]


class TestEvalRouterCsrfCensus(unittest.TestCase):
    """Route-inventory check: the eval router's mutations all enforce CSRF.

    Walks every mutating route on ``app.api.routes.eval.router`` (issue
    #1296 adds this router to the mutation-CSRF census family; the eval
    router only defines POST routes today, and any future mutation added
    there fails here unless it wires ``csrf_protect``).
    """

    _MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

    def _invokes_csrf(self, route) -> bool:
        def walk(deps):
            for dep in deps:
                if getattr(dep, "call", None) is csrf_protect:
                    return True
                if walk(getattr(dep, "dependencies", []) or []):
                    return True
            return False

        return walk(getattr(route.dependant, "dependencies", []) or [])

    def test_eval_router_mutations_all_invoke_csrf_protect(self):
        from app.api.routes import eval as eval_module

        missing = [
            (sorted(route.methods & self._MUTATING), route.path)
            for route in eval_module.router.routes
            if (getattr(route, "methods", None) or set()) & self._MUTATING
            and not self._invokes_csrf(route)
        ]
        self.assertEqual(
            missing,
            [],
            "every mutating eval route must invoke csrf_protect (issue #1296); "
            f"missing: {missing}",
        )

    def test_census_actually_saw_the_three_eval_routes(self):
        """Guard against the census going blind: the three #1296 paths exist.

        A discovery bug that silently enumerates zero routes would make the
        census vacuously green; this pins the three POST paths the issue
        names so the inventory cannot lose them.
        """
        from app.api.routes import eval as eval_module

        post_paths = {
            route.path
            for route in eval_module.router.routes
            if "POST" in (getattr(route, "methods", None) or set())
        }
        self.assertEqual(
            post_paths,
            {"/eval/ragas", "/eval/heuristic", "/eval/live"},
            f"eval router POST inventory changed: {sorted(post_paths)}",
        )


class TestEvalPostCsrfHandshake(unittest.TestCase):
    """Cookie-authenticated POSTs: no CSRF token -> 403, valid pair -> 200."""

    @classmethod
    def setUpClass(cls):
        from app.main import app

        cls.app = app

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")

        init_db(self.db_path)
        run_migrations(self.db_path)

        # Settings the auth + eval paths read at request time.
        self._orig_jwt_secret = settings.jwt_secret_key
        self._orig_users_enabled = settings.users_enabled
        self._orig_eval_enabled = getattr(settings, "eval_enabled", False)
        self._orig_data_dir = settings.data_dir
        settings.jwt_secret_key = "test-secret-key-for-testing-at-least-32-chars-long"
        settings.users_enabled = True
        settings.eval_enabled = True
        # data_dir is a Path in Settings; the live-eval adapter persists run
        # records under <data_dir>/eval-runs, so point it at the temp dir.
        settings.data_dir = Path(self.temp_dir)

        self.test_pool = SQLiteConnectionPool(self.db_path, max_size=5)

        from app.api.deps import (
            get_current_active_user,
            get_db,
            get_embedding_service,
            get_rag_engine,
        )

        def get_test_db():
            conn = self.test_pool.get_connection()
            try:
                yield conn
            finally:
                self.test_pool.release_connection(conn)

        self._get_db = get_db
        self.app.dependency_overrides[get_db] = get_test_db

        # The auth routes issue tokens via get_csrf_manager(), so the app
        # needs a real manager on state (Redis-unavailable -> fallback).
        self._orig_state_csrf_manager = getattr(self.app.state, "csrf_manager", None)
        self.csrf_manager = CSRFManager(redis_url="", ttl=900)
        self.app.state.csrf_manager = self.csrf_manager

        # Eval-route service dependencies: mocked so the CSRF legs observe
        # the routes' own 200s, not service availability.
        mock_embedding = MagicMock()
        mock_embedding.embed_single = AsyncMock(return_value=[0.1] * 384)
        self.app.dependency_overrides[get_embedding_service] = lambda: mock_embedding

        self._engine = MagicMock(spec=["query_retrieve_only"])
        self._engine.query_retrieve_only = AsyncMock(return_value=["A"])
        self.app.dependency_overrides[get_rag_engine] = lambda: self._engine

        # Sanity: no csrf override may exist for this suite (real validator).
        self.assertNotIn(csrf_protect, self.app.dependency_overrides)

        self.client = TestClient(self.app)

        # Real cookie auth: register the first user (superadmin), then log
        # in so subsequent requests carry the login-issued JWT as the
        # access_token cookie (see _csrf_post).
        self.username = f"eval_csrf_{uuid.uuid4().hex[:8]}"
        self.password = "Password123"
        self.access_token = None
        self._register_and_login()

        # The active-user cache is module-level and keyed by user id only;
        # prior suites' entries must not answer for this temp DB's user.
        from app.api.deps import invalidate_active_user_cache

        invalidate_active_user_cache(self.user_id)

    def tearDown(self):
        settings.jwt_secret_key = self._orig_jwt_secret
        settings.users_enabled = self._orig_users_enabled
        settings.eval_enabled = self._orig_eval_enabled
        settings.data_dir = self._orig_data_dir
        self.app.dependency_overrides.clear()
        self.app.state.csrf_manager = self._orig_state_csrf_manager
        self.test_pool.close_all()
        self.csrf_manager = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # ---- auth helpers -------------------------------------------------

    def _csrf_pair(self):
        """Fetch a fresh (cookie, header) CSRF pair from the token endpoint."""
        response = self.client.get("/api/csrf-token")
        self.assertEqual(response.status_code, 200, response.text)
        token = response.json()["csrf_token"]
        cookie = response.cookies.get(CSRF_COOKIE_NAME)
        self.assertIsNotNone(cookie, "CSRF cookie should be set")
        return cookie, token

    def _csrf_post(self, path, payload, cookie=None, token=None):
        """POST with the access_token cookie plus an explicit CSRF pair.

        Authentication rides the ``access_token`` cookie (the channel
        ``get_current_active_user`` reads — the same one the CSRF gate is
        meant to complement); the JWT comes from the login response body.
        The jar's CSRF cookie is dropped first so the explicit pair is the
        only CSRF material transmitted (strict first-value comparison).
        Omitting cookie+token simulates a request with cookie auth but no
        CSRF material at all.
        """
        self.client.cookies.pop(CSRF_COOKIE_NAME, None)
        cookies = {}
        if self.access_token is not None:
            cookies["access_token"] = self.access_token
        if cookie is not None:
            cookies[CSRF_COOKIE_NAME] = cookie
        headers = {"X-CSRF-Token": token} if token is not None else None
        return self.client.post(path, json=payload, cookies=cookies, headers=headers)

    def _register_and_login(self):
        cookie, token = self._csrf_pair()
        reg = self._csrf_post(
            "/api/auth/register",
            {"username": self.username, "password": self.password},
            cookie=cookie,
            token=token,
        )
        self.assertEqual(reg.status_code, 200, f"register failed: {reg.text}")
        self.user_id = reg.json()["user"]["id"]
        self.assertEqual(reg.json()["user"]["role"], "superadmin")
        self.access_token = reg.json()["access_token"]

        cookie, token = self._csrf_pair()
        login = self._csrf_post(
            "/api/auth/login",
            {"username": self.username, "password": self.password},
            cookie=cookie,
            token=token,
        )
        self.assertEqual(login.status_code, 200, f"login failed: {login.text}")
        # From here on the harness authenticates with the login-issued JWT
        # carried as the access_token cookie (see _csrf_post).
        self.access_token = login.json()["access_token"]

    # ---- tests --------------------------------------------------------

    def test_cookie_auth_post_without_csrf_token_is_rejected(self):
        """RED at base: a cookie-authenticated POST with no CSRF material
        must fail 403 with the CSRF error shape, not reach the handler."""
        payload_by_path = {
            "/api/eval/heuristic": HEURISTIC_PAYLOAD,
            "/api/eval/ragas": HEURISTIC_PAYLOAD,
            "/api/eval/live": LIVE_PAYLOAD,
        }
        for path in EVAL_POST_PATHS:
            with self.subTest(path=path):
                response = self._csrf_post(path, payload_by_path[path])
                self.assertEqual(
                    response.status_code,
                    403,
                    f"{path}: expected 403 without CSRF token, got "
                    f"{response.status_code}: {response.text}",
                )
                self.assertEqual(
                    response.json().get("detail"), "CSRF token missing or mismatch"
                )
                self.assertEqual(response.headers.get("x-csrf-error"), "true")

    def test_cookie_auth_post_with_csrf_token_is_accepted(self):
        """Over-blocking guard (GREEN at base and after the fix): the same
        cookie-authenticated POST with the valid double-submit pair reaches
        the handler and returns 200."""
        payload_by_path = {
            "/api/eval/heuristic": HEURISTIC_PAYLOAD,
            "/api/eval/ragas": HEURISTIC_PAYLOAD,
            "/api/eval/live": LIVE_PAYLOAD,
        }
        for path in EVAL_POST_PATHS:
            with self.subTest(path=path):
                cookie, token = self._csrf_pair()
                response = self._csrf_post(
                    path, payload_by_path[path], cookie=cookie, token=token
                )
                self.assertEqual(
                    response.status_code,
                    200,
                    f"{path}: expected 200 with a valid CSRF pair, got "
                    f"{response.status_code}: {response.text}",
                )
                if path != "/api/eval/live":
                    self.assertIn("metrics", response.json())
                else:
                    body = response.json()
                    self.assertIn("run_id", body)
                    self.assertEqual(body["top_k"], LIVE_PAYLOAD["top_k"])

    def test_mismatched_csrf_token_is_rejected(self):
        """A header token that does not match the transmitted cookie value
        fails 403 (strict double-submit) on every eval POST route, even with
        valid cookie auth."""
        payload_by_path = {
            "/api/eval/heuristic": HEURISTIC_PAYLOAD,
            "/api/eval/ragas": HEURISTIC_PAYLOAD,
            "/api/eval/live": LIVE_PAYLOAD,
        }
        for path in EVAL_POST_PATHS:
            with self.subTest(path=path):
                cookie, _ = self._csrf_pair()
                response = self._csrf_post(
                    path,
                    payload_by_path[path],
                    cookie=cookie,
                    token="not-the-cookie-value",
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(
                    response.json().get("detail"), "CSRF token missing or mismatch"
                )
                self.assertEqual(response.headers.get("x-csrf-error"), "true")


if __name__ == "__main__":
    unittest.main()
