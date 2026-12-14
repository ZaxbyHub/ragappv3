"""Supplemental discriminating fixture ownership controls for issue #1390."""
from contextlib import contextmanager
from unittest.mock import Mock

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
def _companion_case(monkeypatch):
    app = companion.app
    monkeypatch.setattr(app, "state", type(app.state)(app.state._state.copy()))
    if hasattr(app.state, "rag_engine"):
        del app.state.rag_engine
    monkeypatch.setattr(app, "dependency_overrides", app.dependency_overrides.copy())
    monkeypatch.setattr(companion.settings, "retrieval_top_k", 10)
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

    with _companion_case(monkeypatch) as case:
        case.test_leg11_error_text_sanitized()
        neighbour.close_all.assert_not_called()
        assert previous_cache == {"b826-neighbour-test-owned": neighbour}
    neighbour.close_all.assert_not_called()
    assert previous_cache == {"b826-neighbour-test-owned": neighbour}


def test_sanitization_leg_restores_its_exact_prior_embedding_override(monkeypatch):
    with _companion_case(monkeypatch) as case:
        key = companion.get_embedding_service
        prior = companion.app.dependency_overrides[key]
        case.test_leg11_error_text_sanitized()
        assert companion.app.dependency_overrides[key] is prior
