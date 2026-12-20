"""Supplemental discriminating fixture ownership controls for issue #1390."""
import ast
from contextlib import contextmanager
from importlib import import_module
from inspect import unwrap
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_q02q03_companions as companion
from _a04_env import RouteEnv, app

from app.api.deps import get_db
from app.models import database


def test_shared_route_fixture_restores_prior_override_on_normal_close(monkeypatch):
    old_override = Mock()
    monkeypatch.setitem(app.dependency_overrides, get_db, old_override)
    before = app.dependency_overrides.copy()
    try:
        env = RouteEnv()
        try:
            assert app.dependency_overrides[get_db] is not old_override
            assert env.create_memory("B826 normal cleanup probe") > 0
        finally:
            env.close()
        assert app.dependency_overrides == before
        assert app.dependency_overrides[get_db] is old_override
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(before)


@contextmanager
def _companion_case(monkeypatch, *, prior_limit=10):
    app = companion.app
    monkeypatch.setattr(app, "state", type(app.state)(app.state._state.copy()))
    if hasattr(app.state, "rag_engine"):
        del app.state.rag_engine
    monkeypatch.setattr(app, "dependency_overrides", app.dependency_overrides.copy())
    monkeypatch.setattr(companion.settings, "retrieval_top_k", prior_limit)
    case = companion.TestCompanions("test_leg11_error_text_sanitized")
    try:
        case.setUp()
        try:
            yield case
        finally:
            case.tearDown()
    finally:
        case.doCleanups()


def test_companion_preserves_the_neighbour_pool(monkeypatch):
    neighbour = Mock()
    previous_cache = {"b826-neighbour-test-owned": neighbour}
    monkeypatch.setattr(database, "_pool_cache", previous_cache)
    # The legacy test imported the shared dictionary directly.
    if hasattr(companion, "_pool_cache"):
        monkeypatch.setattr(companion, "_pool_cache", previous_cache)

    owned_pool = None
    try:
        with _companion_case(monkeypatch) as case:
            case.test_leg11_error_text_sanitized()
            scratch_db = str(companion.settings.data_dir / "app.db")
            owned_pool = database.get_pool(scratch_db)
            assert database.get_pool(scratch_db) is owned_pool
            assert scratch_db not in previous_cache
            assert database._pool_cache[scratch_db] is owned_pool

        assert owned_pool._closed
        assert database._pool_cache is previous_cache
        neighbour.close_all.assert_not_called()
        assert previous_cache == {"b826-neighbour-test-owned": neighbour}
    finally:
        if owned_pool is not None and not owned_pool._closed:
            owned_pool.close_all()


def test_sanitization_leg_restores_its_exact_prior_embedding_override(monkeypatch):
    with _companion_case(monkeypatch) as case:
        key = companion.get_embedding_service
        prior = companion.app.dependency_overrides[key]
        case.test_leg11_error_text_sanitized()
        assert companion.app.dependency_overrides[key] is prior


def test_companion_uses_default_retrieval_limit_after_poisoning(monkeypatch):
    with _companion_case(monkeypatch, prior_limit=0) as case:
        case.test_leg3_no_engine_success_with_recorded_search_args()
        assert case._vstore.calls[-1]["limit"] == 10
    assert companion.settings.retrieval_top_k == 0


def test_a04_route_fixtures_yield_the_shared_environment():
    tests_dir = Path(__file__).resolve().parents[1]
    for path in sorted(tests_dir.glob("test_a04_memory_*.py")):
        body = ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body
        # Include newly added memory route tests with the same env fixture.
        if not any(isinstance(node, ast.FunctionDef) and node.name == "env" for node in body):
            continue
        module = import_module(path.stem)
        fixture = unwrap(module.env)()
        value = next(fixture)
        try:
            assert type(value) is RouteEnv, path.name
        finally:
            with pytest.raises(StopIteration):
                next(fixture)


def test_no_embedded_a04_route_environment_in_memory_tests():
    tests_dir = Path(__file__).resolve().parents[1]
    fixture_calls = {"MemoryStore", "SimpleConnectionPool", "TestClient", "run_migrations"}
    duplicates = []
    # Census the A04 memory suite, including new modules and nested tests.
    for path in sorted(tests_dir.rglob("test_a04_memory_*.py")):
        source = path.read_text(encoding="utf-8")
        if "_RouteEnv" not in source and not all(name in source for name in fixture_calls):
            continue
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if not isinstance(node, ast.ClassDef):
                continue
            calls = {
                call.func.id
                for call in ast.walk(node)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            }
            # Reserve the historical name and catch renamed copies of the old setup.
            if node.name.startswith("_RouteEnv") or fixture_calls <= calls:
                duplicates.append(f"{path.relative_to(tests_dir)}:{node.lineno}:{node.name}")
    assert not duplicates, "embedded A04 route environments: " + ", ".join(duplicates)
