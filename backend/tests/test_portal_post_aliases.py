"""Every PATCH route has a plain-POST alias bound to the same handler.

Production Meridian sits behind a portal that rejects native PATCH and also a
POST carrying ``X-HTTP-Method-Override: PATCH`` (HTML 403 before the app). The
frontend therefore sends a plain POST to a POST alias registered on the same
path as each PATCH route. This module pins:

* the census: for every PATCH route of the real app there is a POST route on
  the identical path whose endpoint is the SAME function object (so the
  rate limiter / auth / token dependencies are shared, not re-implemented),
  with matching route-level kwargs (dependencies, response_model,
  status_code, response_class), hidden from the OpenAPI schema;
* mutation self-checks proving the census helper flags an un-aliased PATCH,
  a differently-bound or visible alias, and, for EACH attribute in
  ``_ROUTE_KWARGS_THAT_MUST_MATCH``, an alias differing in only that attribute;
* the chat-feedback alias (the only limiter-decorated PATCH route today)
  resolves to a slowapi ``_route_limits`` registration, i.e. is rate-limited;
* request-level parity on the real app for ALL PATCH routes: an
  unauthenticated PATCH and POST to the same path get the same status (the
  shared auth gate answers; nothing is mutated), and POST is never 405. This
  proves routing/auth sharing only, not each handler's body behavior;
* behavior of the role alias only: a plain POST runs the real handler with
  its real gates (superadmin + valid token -> 200 and DB updated; admin ->
  403; missing CSRF token -> 403), and the legacy override header still works.
"""

import os
import re
import sys
import types

try:
    import lancedb  # noqa: F401
except ImportError:
    sys.modules["lancedb"] = types.ModuleType("lancedb")
try:
    import pyarrow  # noqa: F401
except ImportError:
    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient

os.environ["JWT_SECRET_KEY"] = (
    "test-jwt-secret-key-for-testing-only-12345678901234567890"
)
os.environ["USERS_ENABLED"] = "true"

from backend.tests.user_route_helpers import create_user, get_token, setup_test_db

from app.main import app as production_app

# This module exercises the real double-submit validator on the alias route.
CSRF_TEST_POLICY = "manages"


def find_unaliased_patch_routes(app: FastAPI) -> tuple[int, list[dict]]:
    """Return (patch_route_count, violations) for ``app``.

    A PATCH route violates the contract when there is not exactly one POST
    route on the identical path, when that POST route's endpoint is not the
    same function object, or when the POST alias is visible in the OpenAPI
    schema.
    """
    openapi_paths = app.openapi()["paths"]
    posts: dict[str, list] = {}
    patches: list = []
    for ctx in iter_route_contexts(app.routes):
        path, methods = ctx.path, ctx.methods
        if not path or not methods:
            continue
        if "POST" in methods:
            posts.setdefault(path, []).append(ctx)
        if "PATCH" in methods:
            patches.append(ctx)

    violations: list[dict] = []
    for patch in patches:
        aliases = posts.get(patch.path, [])
        if len(aliases) != 1:
            violations.append(
                {"path": patch.path, "problem": f"{len(aliases)} POST routes"}
            )
            continue
        alias = aliases[0]
        if alias.endpoint is not patch.endpoint:
            violations.append({"path": patch.path, "problem": "POST endpoint differs"})
        if alias.include_in_schema or "post" in openapi_paths.get(patch.path, {}):
            violations.append({"path": patch.path, "problem": "POST alias in schema"})
        # The shared endpoint covers parameter-level dependencies; route-level
        # decorator kwargs (dependencies=, response_model=, ...) live on the
        # route object and must match too.
        for attr in _ROUTE_KWARGS_THAT_MUST_MATCH:
            if getattr(alias.route, attr, None) != getattr(patch.route, attr, None):
                violations.append(
                    {"path": patch.path, "problem": f"POST alias {attr} differs"}
                )
    return len(patches), violations


_ROUTE_KWARGS_THAT_MUST_MATCH = (
    "dependencies",
    "response_model",
    "status_code",
    "response_class",
)


def _kwarg_probe_gate():  # pragma: no cover - never called
    return None


# attribute -> (PATCH decorator kwargs, POST alias decorator kwargs); in each
# pair ONLY that attribute differs. Keyed independently of the enforced tuple
# so dropping an attribute from the tuple turns its probe RED.
_KWARG_PROBES = {
    "dependencies": ({"dependencies": [Depends(_kwarg_probe_gate)]}, {}),
    "response_model": ({"response_model": dict}, {}),
    "status_code": ({"status_code": 201}, {}),
    "response_class": (
        {"response_class": JSONResponse},
        {"response_class": PlainTextResponse},
    ),
}


class TestPatchPostAliasCensus:
    def test_every_patch_route_has_same_handler_post_alias_hidden_from_schema(self):
        count, violations = find_unaliased_patch_routes(production_app)
        assert count >= 12, f"census walked only {count} PATCH routes (vacuous?)"
        assert violations == []

    def test_census_flags_unaliased_patch_route(self):
        probe = FastAPI()

        @probe.patch("/things/{thing_id}")
        async def patch_thing(thing_id: int):  # pragma: no cover - never called
            return {}

        count, violations = find_unaliased_patch_routes(probe)
        assert count == 1
        assert violations == [
            {"path": "/things/{thing_id}", "problem": "0 POST routes"}
        ]

    def test_census_flags_alias_bound_to_other_handler_or_visible(self):
        probe = FastAPI()

        @probe.patch("/things/{thing_id}")
        async def patch_thing(thing_id: int):  # pragma: no cover - never called
            return {}

        @probe.post("/things/{thing_id}")
        async def other_handler(thing_id: int):  # pragma: no cover - never called
            return {}

        _, violations = find_unaliased_patch_routes(probe)
        problems = {v["problem"] for v in violations}
        assert problems == {"POST endpoint differs", "POST alias in schema"}

    def test_every_enforced_route_kwarg_has_a_mutation_probe(self):
        # Adding an attribute to the enforced tuple without a probe must fail.
        assert set(_KWARG_PROBES) == set(_ROUTE_KWARGS_THAT_MUST_MATCH)

    @pytest.mark.parametrize("attr", sorted(_KWARG_PROBES))
    def test_census_flags_alias_differing_in_only_this_route_kwarg(self, attr):
        patch_kwargs, post_kwargs = _KWARG_PROBES[attr]

        probe = FastAPI()

        @probe.patch("/things/{thing_id}", **patch_kwargs)
        @probe.post("/things/{thing_id}", include_in_schema=False, **post_kwargs)
        async def patch_thing(thing_id: int):  # pragma: no cover - never called
            return {}

        _, violations = find_unaliased_patch_routes(probe)
        assert violations == [
            {"path": "/things/{thing_id}", "problem": f"POST alias {attr} differs"}
        ]

    def test_matching_route_kwargs_are_not_flagged(self):
        probe = FastAPI()

        @probe.patch("/things/{thing_id}", status_code=201)
        @probe.post("/things/{thing_id}", include_in_schema=False, status_code=201)
        async def patch_thing(thing_id: int):  # pragma: no cover - never called
            return {}

        assert find_unaliased_patch_routes(probe) == (1, [])


def _patch_route_contexts(app: FastAPI) -> list:
    return [
        ctx
        for ctx in iter_route_contexts(app.routes)
        if ctx.path and ctx.methods and "PATCH" in ctx.methods
    ]


class TestAliasRateLimitAndParity:
    def test_chat_feedback_alias_is_rate_limited_like_the_patch(self):
        from app.limiter import limiter

        path = "/api/chat/sessions/{session_id}/messages/{message_id}/feedback"
        by_method = {
            method: ctx
            for ctx in iter_route_contexts(production_app.routes)
            if ctx.path == path and ctx.methods
            for method in ctx.methods & {"PATCH", "POST"}
        }
        assert set(by_method) == {"PATCH", "POST"}
        for method, ctx in by_method.items():
            endpoint = ctx.endpoint
            key = f"{endpoint.__module__}.{endpoint.__name__}"
            assert hasattr(endpoint, "__wrapped__"), (
                f"{method} {path} endpoint is not limiter-wrapped"
            )
            assert key in limiter._route_limits, (
                f"{method} {path} resolves to {key}, not a limiter registration"
            )

    def test_every_limited_patch_route_alias_resolves_to_a_limiter_key(self):
        from app.limiter import limiter

        limited = 0
        for patch in _patch_route_contexts(production_app):
            key = f"{patch.endpoint.__module__}.{patch.endpoint.__name__}"
            if key not in limiter._route_limits and (
                key not in limiter._dynamic_route_limits
            ):
                continue
            limited += 1
            (alias,) = [
                ctx
                for ctx in iter_route_contexts(production_app.routes)
                if ctx.path == patch.path and ctx.methods and "POST" in ctx.methods
            ]
            alias_key = f"{alias.endpoint.__module__}.{alias.endpoint.__name__}"
            assert alias_key == key, patch.path
            assert hasattr(alias.endpoint, "__wrapped__"), patch.path
        assert limited >= 1, "no limited PATCH route found (vacuous?)"

    def test_unauthenticated_post_matches_patch_status_on_every_patch_route(self):
        # Lifespan is not started (no ``with``), so no DB/pool is touched; the
        # auth dependency rejects both requests before any handler body runs.
        client = TestClient(production_app, raise_server_exceptions=False)
        client.headers["user-agent"] = ""
        contexts = _patch_route_contexts(production_app)
        assert len(contexts) >= 12, f"walked only {len(contexts)} PATCH routes"
        try:
            for ctx in contexts:
                url = re.sub(r"\{[^}]+\}", "1", ctx.path)
                patch_resp = client.patch(url, json={})
                post_resp = client.post(url, json={})
                assert patch_resp.status_code in (401, 403), (url, patch_resp.text)
                assert post_resp.status_code != 405, url
                assert post_resp.status_code == patch_resp.status_code, url
                assert post_resp.json() == patch_resp.json(), url
        finally:
            client.close()


class TestRolePostAlias:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        from app.api import deps
        from app.api.routes.users import router as users_router
        from app.config import settings
        from app.middleware.portal_resilience import MethodOverrideMiddleware
        from app.models.database import SQLiteConnectionPool, _pool_cache
        from app.security import CSRF_COOKIE_NAME, CSRFManager

        self.cookie_name = CSRF_COOKIE_NAME
        # monkeypatch restores both settings unconditionally at teardown, even
        # if a later setup step raises.
        monkeypatch.setattr(settings, "users_enabled", True)
        monkeypatch.setattr(settings, "jwt_secret_key", os.environ["JWT_SECRET_KEY"])
        db_path = str(tmp_path / "test.db")
        _pool_cache.clear()
        self.conn = setup_test_db(db_path)
        pool = None
        self.client = None
        try:
            self.superadmin_id = create_user(
                self.conn, "superadmin", "pass123", "superadmin"
            )
            self.admin_id = create_user(self.conn, "admin", "pass123", "admin")
            self.member_id = create_user(self.conn, "member", "pass123", "member")

            app = FastAPI()
            app.include_router(users_router)
            app.add_middleware(MethodOverrideMiddleware)
            app.state.csrf_manager = CSRFManager(redis_url="", ttl=900)
            self.csrf_token = app.state.csrf_manager.generate_token()

            pool = SQLiteConnectionPool(db_path, max_size=3)

            def override_get_db():
                conn = pool.get_connection()
                try:
                    yield conn
                finally:
                    pool.release_connection(conn)

            app.dependency_overrides[deps.get_db] = override_get_db

            self.client = TestClient(app)
            self.client.headers["user-agent"] = ""
            yield
        finally:
            if self.client is not None:
                self.client.close()
            _pool_cache.clear()
            self.conn.close()
            if pool is not None:
                pool.close_all()

    def _post_role(self, token_user, *, csrf=True, extra_headers=None):
        uid, name, role = token_user
        headers = {"Authorization": f"Bearer {get_token(uid, name, role)}"}
        if csrf:
            headers["X-CSRF-Token"] = self.csrf_token
            headers["Cookie"] = f"{self.cookie_name}={self.csrf_token}"
        headers.update(extra_headers or {})
        return self.client.post(
            f"/users/{self.member_id}/role", json={"role": "viewer"}, headers=headers
        )

    def _role_in_db(self):
        row = self.conn.execute(
            "SELECT role FROM users WHERE id = ?", (self.member_id,)
        ).fetchone()
        return row[0]

    def test_plain_post_superadmin_changes_role(self):
        response = self._post_role((self.superadmin_id, "superadmin", "superadmin"))
        assert response.status_code == 200
        assert response.json()["role"] == "viewer"
        assert self._role_in_db() == "viewer"

    def test_plain_post_admin_is_forbidden(self):
        response = self._post_role((self.admin_id, "admin", "admin"))
        assert response.status_code == 403
        assert self._role_in_db() == "member"

    def test_plain_post_without_csrf_token_is_forbidden(self):
        # Bearer auth is present; only the CSRF header and cookie are omitted,
        # so the 403 must come from the CSRF gate, not the role gate.
        response = self._post_role(
            (self.superadmin_id, "superadmin", "superadmin"), csrf=False
        )
        assert response.status_code == 403
        assert "CSRF" in response.json()["detail"]
        assert self._role_in_db() == "member"

    def test_post_with_legacy_override_header_still_reaches_handler(self):
        response = self._post_role(
            (self.superadmin_id, "superadmin", "superadmin"),
            extra_headers={"X-HTTP-Method-Override": "PATCH"},
        )
        assert response.status_code == 200
        assert self._role_in_db() == "viewer"
