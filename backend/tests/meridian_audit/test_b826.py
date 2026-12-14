"""Executable acceptance for #1390's memory and retrieval test fixtures."""
import ast
import shutil
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import _a04_env
import pytest
from _a04_env import RouteEnv, app

from app.api.deps import get_db

_A04_CASES = {
    "legacy_tags": ("test_legacy_non_string_tags_do_not_500_the_list",),
    "legacy_tags_content": ("test_legacy_tags_keep_string_elements_only",),
    "update_conflict": ("test_stale_token_update_is_rejected",),
    "route_atomicity": (
        "test_delete_failure_after_stale_marking_commits_nothing",
        "test_stale_marking_failure_aborts_delete",
        "test_update_with_failing_claim_invalidation_keeps_old_content",
    ),
    "update_window": ("test_fresh_token_update_is_accepted", "test_write_in_check_begin_window_is_caught"),
    "update_fields": ("test_identical_content_save_keeps_embedding", "test_explicit_null_clears_category"),
    "list_bounds": ("test_list_is_bounded",),
    "update_recheck": ("test_conflict_response_body_is_pinned", "test_row_deleted_before_recheck_returns_404"),
    "route_importance": ("test_zero_importance_round_trips_on_list", "test_zero_importance_round_trips_on_update"),
    "list_pagination": (
        "test_default_page_is_newest_two_hundred", "test_offset_pages_the_tail",
        "test_small_limit_honored", "test_limit_above_max_rejected",
    ),
}


def _optional_tree():
    prefixes = ("lancedb", "pyarrow", "unstructured")
    return {
        name: module for name, module in sys.modules.copy().items()
        if name.split(".", 1)[0] in prefixes
    }


def _a04_setup_rollback(monkeypatch, tmp_path):
    marker = object()
    monkeypatch.setitem(app.dependency_overrides, get_db, marker)
    overrides = app.dependency_overrides.copy()
    scratch = tmp_path / "route-environment"
    original_failure = RuntimeError("synthetic failure after route overrides were installed")
    opened_pools = []
    closed_pools = []
    pool_type = _a04_env.SimpleConnectionPool
    store_pool_type = _a04_env.SQLiteConnectionPool
    close_test_pool = pool_type.close_all
    close_store_pool = store_pool_type.close_all

    def track_test_close(pool):
        closed_pools.append(pool)
        return close_test_pool(pool)

    def track_store_close(pool):
        closed_pools.append(pool)
        return close_store_pool(pool)

    def make_temp(*args, **kwargs):
        scratch.mkdir()
        return str(scratch)

    def make_store_pool(*args, **kwargs):
        pool = store_pool_type(*args, **kwargs)
        opened_pools.append(pool)
        return pool

    def make_test_pool(*args, **kwargs):
        pool = pool_type(*args, **kwargs)
        opened_pools.append(pool)
        return pool

    def fail_after_install(self):
        assert app.dependency_overrides[get_db] is not marker
        raise original_failure

    monkeypatch.setattr(_a04_env.tempfile, "mkdtemp", make_temp)
    monkeypatch.setattr(_a04_env, "SQLiteConnectionPool", make_store_pool)
    monkeypatch.setattr(_a04_env, "SimpleConnectionPool", make_test_pool)
    monkeypatch.setattr(pool_type, "get_connection", fail_after_install)
    monkeypatch.setattr(pool_type, "close_all", track_test_close)
    monkeypatch.setattr(store_pool_type, "close_all", track_store_close)

    try:
        with pytest.raises(RuntimeError) as raised:
            RouteEnv()
        assert raised.value is original_failure
        assert len(opened_pools) == 2
        assert app.dependency_overrides == overrides
        assert len(closed_pools) == 2
        assert all(pool in closed_pools for pool in opened_pools)
        assert not scratch.exists()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)
        for pool in opened_pools:
            if pool not in closed_pools:
                pool.close_all()
        if scratch.exists():
            shutil.rmtree(scratch)


def _optional_module_rollback(monkeypatch, _tmp_path):
    monkeypatch.setitem(sys.modules, "unstructured.partition.auto", None)
    before = _optional_tree()
    original_failure = RuntimeError("synthetic failure inside optional dependency scope")

    try:
        with pytest.raises(RuntimeError) as raised:
            scope = _a04_env.stub_optional_modules()
            with scope if scope is not None else nullcontext():
                assert callable(sys.modules["unstructured.partition.auto"].partition)
                raise original_failure
        assert raised.value is original_failure
        assert _optional_tree() == before
    finally:
        for name in _optional_tree().keys() - before.keys():
            sys.modules.pop(name)
        sys.modules.update(before)


@pytest.mark.parametrize(
    "check", [_a04_setup_rollback, _optional_module_rollback], ids=["setup", "optional-modules"],
)
def test_b826_ac01(monkeypatch, tmp_path, check):
    check(monkeypatch, tmp_path)


def test_b826_ac02():
    env = RouteEnv()
    try:
        memory_id = env.create_memory("old text")
        with patch(
            "app.services.wiki_store.WikiStore.mark_claims_stale_by_memory",
            side_effect=RuntimeError("injected invalidation failure"),
        ) as invalidate:
            response = env.quiet_client.put(f"/api/memories/{memory_id}", json={"content": "new text"})
        invalidate.assert_called_once()
        assert response.status_code == 500
        assert env.fetch_row("SELECT content FROM memories WHERE id = ?", (memory_id,))[0] == "old text"
    finally:
        env.close()


def test_b826_ac03():
    tests_dir = Path(__file__).resolve().parents[1]
    for key, selectors in _A04_CASES.items():
        source = tests_dir / f"test_a04_memory_{key}.py"
        body = ast.parse(source.read_text(encoding="utf-8"), filename=str(source)).body
        assert not any(isinstance(node, ast.ClassDef) and node.name == "_RouteEnv" for node in body), key
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "_a04_env"
            and any(alias.name == "RouteEnv" for alias in node.names)
            for node in body
        ), key
        assert {
            node.name for node in body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
        } == set(selectors), key


def _empty_engine(companion):
    engine = companion._make_fake_engine(rerank_success=False)
    original = engine._execute_retrieval

    async def empty_results(*args, **kwargs):
        result = await original(*args, **kwargs)
        return ([], *result[1:])

    engine._execute_retrieval = empty_results
    return engine


def _companion_state(scoped, companion, *, poisoned):
    # Outer test boundary restores every value even when the legacy fixture leaks.
    previous_state = companion.app.state
    state = type(previous_state)(previous_state._state.copy())
    scoped.setattr(companion.app, "state", state)
    if hasattr(state, "rag_engine"):
        del state.rag_engine
    if poisoned:
        engine = _empty_engine(companion)
        state.rag_engine = engine
    else:
        engine = None

    for attr in ("jwt_secret_key", "users_enabled", "data_dir", "agentic_rag_enabled"):
        scoped.setattr(companion.settings, attr, getattr(companion.settings, attr))
    scoped.setattr(companion.settings, "retrieval_top_k", 0 if poisoned else 10)
    scoped.setenv("JWT_SECRET_KEY", "b826-outer-test-fixture-placeholder-only")
    scoped.setattr(companion.app, "dependency_overrides", companion.app.dependency_overrides.copy())
    for dependency in (
        companion.get_db, companion.get_vector_store, companion.get_embedding_service,
        companion.get_evaluate_policy, companion.get_current_active_user,
    ):
        companion.app.dependency_overrides.pop(dependency, None)
    return engine


def _companion_result(case, method):
    from unittest import TestResult

    result = TestResult()
    case(method).run(result)
    assert result.testsRun == 1
    return result


def _companion_passed(result):
    assert result.wasSuccessful(), "\n".join(failure for _, failure in [*result.failures, *result.errors])


def test_b826_ac04(monkeypatch):
    import test_q02q03_companions as companion

    with monkeypatch.context() as scoped:
        engine = _companion_state(scoped, companion, poisoned=True)
        _companion_passed(_companion_result(
            companion.TestCompanions, "test_leg21_successful_retrieval_reports_success",
        ))
        assert companion.app.state.rag_engine is engine
        assert companion.settings.retrieval_top_k == 0


def test_b826_ac05(monkeypatch, tmp_path):
    import test_q02q03_companions as companion

    from app.models import database

    with monkeypatch.context() as scoped:
        engine = _companion_state(scoped, companion, poisoned=True)
        marker = object()
        scoped.setitem(companion.app.dependency_overrides, companion.get_db, marker)
        scoped.delenv("JWT_SECRET_KEY", raising=False)
        scoped.setattr(companion.settings, "jwt_secret_key", "test-prior-companion-jwt-32chars")
        scoped.setattr(companion.settings, "users_enabled", False)
        scoped.setattr(companion.settings, "data_dir", tmp_path)
        scoped.setattr(companion.settings, "agentic_rag_enabled", True)
        settings_names = (
            "jwt_secret_key", "users_enabled", "data_dir", "agentic_rag_enabled", "retrieval_top_k",
        )
        prior_settings = {name: getattr(companion.settings, name) for name in settings_names}
        prior_cache = database._pool_cache
        scoped.setattr(database, "_pool_cache", prior_cache)
        overrides = companion.app.dependency_overrides.copy()
        scratch = tmp_path / "companion-environment"

        def make_temp(*args, **kwargs):
            scratch.mkdir()
            return str(scratch)

        failure = RuntimeError("B826 injected companion fixture failure")
        scoped.setattr(companion.tempfile, "mkdtemp", make_temp)
        try:
            with patch.object(companion, "init_db", side_effect=failure) as init:
                result = _companion_result(
                    companion.TestCompanions, "test_leg21_successful_retrieval_reports_success",
                )
            init.assert_called_once_with(str(scratch / "app.db"))
            assert not result.failures
            assert len(result.errors) == 1
            assert str(failure) in result.errors[0][1]
            assert companion.app.state.rag_engine is engine
            assert companion.app.dependency_overrides == overrides
            actual_settings = {name: getattr(companion.settings, name) for name in settings_names}
            assert actual_settings == prior_settings
            assert "JWT_SECRET_KEY" not in companion.os.environ
            assert database._pool_cache is prior_cache
            assert not scratch.exists()
        finally:
            if scratch.exists():
                shutil.rmtree(scratch)


def _run_seeded_polluter(companion, engine, *, restore, abort):
    state = companion.app.state
    prior_limit = companion.settings.retrieval_top_k
    missing = object()
    prior_engine = getattr(state, "rag_engine", missing)
    try:
        state.rag_engine = engine
        companion.settings.retrieval_top_k = 0
        if abort:
            raise RuntimeError("synthetic polluter abort")
    finally:
        if restore:
            companion.settings.retrieval_top_k = prior_limit
            if prior_engine is missing:
                del state.rag_engine
            else:
                state.rag_engine = prior_engine


def test_b826_ac06(monkeypatch):
    import test_q02q03_companions as companion

    sanitizes_error = "test_leg11_error_text_sanitized"
    returns_sources = "test_leg21_successful_retrieval_reports_success"

    class VisibleInheritedEngine(companion.TestCompanions):
        def setUp(self):
            inherited = getattr(companion.app.state, "rag_engine", None)
            super().setUp()
            if inherited is not None:
                # Disable entry isolation so the real route witnesses leaked state.
                companion.app.state.rag_engine = inherited

    for abort, methods in (
        (False, ((sanitizes_error, "True is not false"), (returns_sources, "an allowed retrieval must return sources"))),
        (True, ((returns_sources, "an allowed retrieval must return sources"), (sanitizes_error, "True is not false"))),
    ):
        for method, expected in methods:
            for restore in (True, False):
                with monkeypatch.context() as scoped:
                    _companion_state(scoped, companion, poisoned=False)
                    engine = _empty_engine(companion)
                    if abort:
                        with pytest.raises(RuntimeError, match="synthetic polluter abort"):
                            _run_seeded_polluter(companion, engine, restore=restore, abort=True)
                    else:
                        _run_seeded_polluter(companion, engine, restore=restore, abort=False)
                    assert getattr(companion.app.state, "rag_engine", None) is (None if restore else engine)
                    assert companion.settings.retrieval_top_k == (10 if restore else 0)
                    control = _companion_result(VisibleInheritedEngine, method)
                    if restore:
                        _companion_passed(control)
                    else:
                        assert not control.errors
                        assert len(control.failures) == 1
                        assert expected in control.failures[0][1]

    for polluted_order, methods in (
        ((True, False), (sanitizes_error, returns_sources)),
        ((False, True), (returns_sources, sanitizes_error)),
    ):
        for polluted in polluted_order:
            with monkeypatch.context() as scoped:
                engine = _companion_state(scoped, companion, poisoned=polluted)
                for method in methods:
                    _companion_passed(_companion_result(companion.TestCompanions, method))
                    assert getattr(companion.app.state, "rag_engine", None) is engine
