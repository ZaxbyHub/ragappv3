"""Synthetic contract tests for scripts/check_double_hold_routes.py.

The guardrail is the #1199 defect-class gate (C-DBLHOLD-1/2/3). Running it
against the live routes tree proves only that today's known shape is
recognized; these tests pin its CONTRACTS on synthetic sources so each rule
and classification is proven to bite independently of the live tree:

- unknown require_*/get_current*-prefixed handler-default dependency fails closed (C-DBLHOLD-2 scanned lane)
- every acquisition form is detected under a holding dependency
  (get_connection_async, get_connection, connection_async, connection)
- a direct Depends(get_db) default is itself a holding dependency
- non-holding gates (require_scope, require_model_ready, ...) pass with
  their own acquisition-free bodies
- the migrated request-scoped shape passes cleanly
- manual release under a holding dependency trips C-DBLHOLD-3 even with no
  acquisition
- the documented draft_room upload_draft_input exception is honored by
  (file, handler) name and is NARROW (a different handler in the same file
  is not exempt)
- the helper lane (issue #1217): an acquisition or release inside a
  same-module helper the handler awaits or calls inline is attributed to the
  handler (also when nested in ``wait_for``/``gather``/``shield``); only a
  helper call handed to ``create_task``/``ensure_future``/``add_task`` is
  not followed; a guarded ``if conn is None`` pool fallback still counts

RED for these contracts wherever the corresponding rule is missing from the
script; GREEN with the script as shipped.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_double_hold_routes.py"
_spec = importlib.util.spec_from_file_location("check_double_hold_routes", _SCRIPT)
guard = importlib.util.module_from_spec(_spec)
sys.modules["check_double_hold_routes"] = guard
_spec.loader.exec_module(guard)


def _route(handler: str, defaults: str, body: str) -> str:
    return (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        f"@router.get('/x')\n"
        f"async def {handler}({defaults}):\n"
        f"    {body}\n"
    )


def test_unknown_auth_dependency_fails_closed():
    src = _route(
        "h",
        "_a=Depends(require_brand_new_gate)",
        "return 1",
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-2" in v and "require_brand_new_gate" in v for v in violations), violations


def test_every_acquisition_form_detected_under_holding_dep():
    for body in (
        "conn = await pool.get_connection_async()",
        "conn = pool.get_connection()",
        "async with db_pool.connection_async() as conn:\n        pass",
        "with db_pool.connection() as conn:\n        pass",
    ):
        src = _route(
            "h",
            "user=Depends(require_role('admin'))",
            body,
        )
        violations = guard.scan_source("synthetic.py", src)
        assert any("C-DBLHOLD-1" in v for v in violations), (body, violations)


def test_direct_get_db_default_is_holding():
    src = _route(
        "h",
        "conn=Depends(get_db)",
        "async with db_pool.connection():\n        pass",
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_get_evaluate_policy_is_holding():
    src = _route(
        "h",
        "evaluate=Depends(get_evaluate_policy)",
        "conn = await pool.get_connection_async()",
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_non_holding_gates_pass_with_clean_body():
    for gate in ("require_scope", "require_service_account", "require_model_ready",
                 "require_ingest_ready", "require_kms_enabled"):
        src = _route("h", f"_a=Depends({gate}('x'))" if gate != "require_model_ready"
                     else "_a=Depends(require_model_ready)", "return 1")
        assert guard.scan_source("synthetic.py", src) == [], gate


def test_migrated_request_scoped_shape_passes():
    src = _route(
        "h",
        "user=Depends(require_role('admin')), db=Depends(get_db)",
        "conn = db\n    return 1",
    )
    assert guard.scan_source("synthetic.py", src) == []


def test_manual_release_under_holding_dep_trips_release_rule():
    src = _route(
        "h",
        "user=Depends(require_role('admin')), db=Depends(get_db)",
        "conn = db\n    pool.release_connection(conn)\n    return 1",
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-3" in v for v in violations), violations
    assert not any("C-DBLHOLD-1" in v for v in violations), violations


def test_draft_room_exception_is_narrow_and_exact():
    # Approved shape: connection_async INSIDE the nested _commit_upload task.
    excepted = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    return 1\n"
    )
    assert guard.scan_source("draft_room.py", excepted) == []
    sibling = _route(
        "some_other_handler",
        "user=Depends(require_role('admin'))",
        "async with db_pool.connection_async():\n        pass",
    )
    assert any("C-DBLHOLD-1" in v for v in guard.scan_source("draft_room.py", sibling))
    other_file = _route(
        "upload_draft_input",
        "user=Depends(require_role('admin'))",
        "async with db_pool.connection_async():\n        pass",
    )
    assert any("C-DBLHOLD-1" in v for v in guard.scan_source("other.py", other_file))


def test_draft_exception_does_not_hide_other_acquisitions():
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    conn = await pool.get_connection_async()\n"
        "    return 1\n"
    )
    violations = guard.scan_source("draft_room.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_draft_exception_rejects_disallowed_form_inside_commit_task():
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        conn = await pool.get_connection_async()\n"
        "    return 1\n"
    )
    violations = guard.scan_source("draft_room.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_draft_exception_still_fires_manual_release():
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    pool.release_connection(conn)\n"
        "    return 1\n"
    )
    violations = guard.scan_source("draft_room.py", src)
    assert any("C-DBLHOLD-3" in v for v in violations), violations


def test_get_current_prefixed_unclassified_dependency_fails_closed():
    """The fail-closed lane covers BOTH name prefixes.

    Regression pin: deleting the ``get_current`` half of
    ``_is_unclassified_auth`` must not survive this suite (the previous
    suite only exercised a ``require_``-prefixed unknown name, so that half
    of the rule was unpinned).
    """
    src = _route(
        "h",
        "_a=Depends(get_current_brand_new_gate)",
        "return 1",
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-2" in v for v in violations), violations


def test_classified_name_sets_are_pinned():
    """Every classified dependency name is pinned by this suite.

    Regression pin: removing a name from HOLDING_AUTH or NON_HOLDING_AUTH
    (e.g. ``get_current_active_user`` — the auth-chain gate used across the
    users routes) silently disables C-DBLHOLD-1/3 for routes using it and
    survives the behavioural tests, because the fail-closed rule only
    catches NEW unclassified names. Pin the SETS themselves.
    """
    assert guard.HOLDING_AUTH == {
        "require_role",
        "require_admin_role",
        "require_vault_permission",
        "require_document_admin",
        "get_current_active_user",
        "get_current_user_or_service_account",
        "_optional_current_user",
        "get_evaluate_policy",
        "get_db",
    }
    assert guard.NON_HOLDING_AUTH == {
        "require_scope",
        "require_service_account",
        "require_model_ready",
        "require_ingest_ready",
        "require_kms_enabled",
        "require_health_probe_auth",
        "require_deep_health_probe_auth",
    }


@pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete"])
def test_every_router_method_is_scanned(method):
    """All five router methods must be scanned, not just get/post.

    Regression pin: dropping put/patch/delete from ROUTER_METHODS would
    silently unscanned 54 of the repo's 262 routes (and 6 of the 18
    organizations handlers) while every other test stayed green.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        f"@router.{method}('/x')\n"
        "async def h(user=Depends(require_role('admin'))):\n"
        "    conn = await pool.get_connection_async()\n"
        "    return 1\n"
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), (method, violations)


def test_draft_room_acquisition_outside_commit_upload_still_fires():
    """Only acquisitions INSIDE _commit_upload are exempt.

    Regression pin: dropping the ``nf.name == "_commit_upload"`` check (or
    the line-range narrowing) would exempt every nested function in the
    handler, letting a new acquisition inside the handler body pass.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    async with db_pool.connection_async() as conn:\n"
        "        pass\n"
        "    return 1\n"
    )
    violations = guard.scan_source("draft_room.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_keyword_only_dependency_is_scanned():
    """Keyword-only dependency defaults are scanned too.

    Regression pin: ignoring ``kw_defaults`` would unscanned every
    keyword-only auth dependency.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.get('/x')\n"
        "async def h(*, user=Depends(require_role('admin'))):\n"
        "    conn = await pool.get_connection_async()\n"
        "    return 1\n"
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_attribute_form_dependency_is_scanned():
    """``Depends(module.callable)`` is resolved to the callable's name.

    Regression pin: ignoring the attribute form would leave
    ``Depends(deps.get_db)``-style dependencies unscanned.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "import app.api.deps as deps\n"
        "router = APIRouter()\n"
        "\n"
        "@router.get('/x')\n"
        "async def h(user=Depends(deps.get_db)):\n"
        "    conn = await pool.get_connection_async()\n"
        "    return 1\n"
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_second_nested_function_acquisition_still_fires():
    """A SECOND nested function's acquisition must not be exempt.

    Regression pin: dropping the ``_commit_upload`` name check (or loosening
    it to any underscore-prefixed name) made every nested function exempt,
    while a stray acquisition placed directly in the handler body did not
    detect it. The stray acquisition must live in a second nested function.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    async def _compensate():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    return 1\n"
    )
    violations = guard.scan_source("draft_room.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_call_attribute_depends_form_is_scanned():
    """``Depends(module.callable(...))`` resolves to the callable's name.

    Regression pin: dropping the call-attribute branch of the dependency
    resolver left ``Depends(deps.require_role('admin'))`` unscanned.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "import app.api.deps as deps\n"
        "router = APIRouter()\n"
        "\n"
        "@router.get('/x')\n"
        "async def h(user=Depends(deps.require_role('admin'))):\n"
        "    conn = await pool.get_connection_async()\n"
        "    return 1\n"
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_draft_room_exception_is_file_scoped():
    """The exception is keyed by (file, handler) — not by handler alone.

    Regression pin: keying the exception by handler name only would exempt
    an ``upload_draft_input`` in a DIFFERENT file, where the nested
    ``_commit_upload`` exemption must not apply.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    return 1\n"
    )
    violations = guard.scan_source("other.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_draft_room_exception_matches_the_exact_function_name():
    """Only the EXACT ``_commit_upload`` nested function is exempt.

    Regression pin: loosening the name check to a prefix match
    (``startswith("_commit")``) would silently exempt a sibling nested
    function such as ``_commit_audit`` in the same handler.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.post('/x')\n"
        "async def upload_draft_input(user=Depends(require_role('admin'))):\n"
        "    async def _commit_upload():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    async def _commit_audit():\n"
        "        async with db_pool.connection_async() as conn:\n"
        "            pass\n"
        "    return 1\n"
    )
    violations = guard.scan_source("draft_room.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_bare_attribute_decorator_form_is_scanned():
    """The scanner accepts the bare-attribute decorator form too.

    Regression pin: the bare-attribute branch of the decorator check had no
    test, so it could be deleted without any test failing.
    """
    src = (
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        "@router.get\n"
        "async def h(user=Depends(require_role('admin'))):\n"
        "    conn = await pool.get_connection_async()\n"
        "    return 1\n"
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v for v in violations), violations


def test_main_scans_the_live_routes_tree(tmp_path, monkeypatch, capsys):
    """The gate's own entry point must scan the LIVE tree, not nothing.

    Regression pin: ``main()`` used to report a clean scan (exit 0) when
    the routes directory yielded no files, so a relocated or empty routes
    tree would look like a passing gate. This drives ``main()`` against the
    real repository and asserts it scanned the route modules - including
    organizations.py - and reported zero violations.
    """
    seen: list[str] = []
    real_scan_file = guard.scan_file

    def recording_scan_file(path):
        seen.append(path.name)
        return real_scan_file(path)

    monkeypatch.setattr(guard, "scan_file", recording_scan_file)
    exit_code = guard.main()
    out = capsys.readouterr().out
    assert exit_code == 0, (exit_code, out)
    assert seen, "main() scanned no route modules"
    assert "organizations.py" in seen, sorted(seen)[:10]
    assert "chat.py" in seen, sorted(seen)[:10]
    assert out.strip().splitlines()[-1] == "0", out


def test_main_fails_closed_when_no_route_modules_are_found(tmp_path, monkeypatch, capsys):
    """An empty routes tree must FAIL, not report a clean scan."""

    class _FakePath:
        """Stands in for pathlib.Path inside the guard module only.

        ``resolve()`` returns a real (nonexistent) path under tmp_path, so
        the guard's own ``parents``/``__truediv__``/``glob`` calls operate
        on real pathlib semantics: the routes directory it derives does
        not exist, and globbing it yields no modules - the empty-scan
        condition the guard must refuse.
        """

        def __init__(self, *args, **kwargs):
            self._args = args

        def resolve(self):
            return tmp_path / "nowhere"

    monkeypatch.setattr(guard, "Path", _FakePath)
    exit_code = guard.main()
    err = capsys.readouterr().err
    assert exit_code == 2, (exit_code, err)
    assert "no route modules found" in err, err


def _route_with_helper(defaults: str, handler_body: str, helper: str) -> str:
    return (
        "import asyncio\n"
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n"
        "\n"
        f"{helper}\n"
        "\n"
        "@router.post('/x')\n"
        f"async def h({defaults}):\n"
        f"    {handler_body}\n"
    )


_ASYNC_ACQUIRING_HELPER = (
    "async def _do_work(db_pool):\n"
    "    conn = await db_pool.get_connection_async()\n"
    "    return conn"
)


def test_awaited_helper_acquisition_is_attributed_to_handler():
    """#1217 shape: the handler awaits a module-level helper that checks out."""
    src = _route_with_helper(
        "user=Depends(require_vault_permission('write'))",
        "return await _do_work(pool)",
        _ASYNC_ACQUIRING_HELPER,
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any(
        "C-DBLHOLD-1" in v and "(in _do_work)" in v for v in violations
    ), violations


def test_bare_sync_helper_acquisition_and_release_are_attributed():
    helper = (
        "def _audit(db_pool):\n"
        "    conn = db_pool.get_connection()\n"
        "    db_pool.release_connection(conn)"
    )
    src = _route_with_helper(
        "user=Depends(require_role('admin'))",
        "_audit(pool)\n    return 1",
        helper,
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v and "(in _audit)" in v for v in violations), violations
    assert any("C-DBLHOLD-3" in v and "(in _audit)" in v for v in violations), violations


def test_task_spawned_helper_is_not_followed():
    """A fire-and-forget task owns its own connection lifetime."""
    src = _route_with_helper(
        "user=Depends(require_role('admin'))",
        "asyncio.create_task(_do_work(pool))\n    return 1",
        _ASYNC_ACQUIRING_HELPER,
    )
    assert guard.scan_source("synthetic.py", src) == []


def test_helper_under_non_holding_dependency_passes():
    src = _route_with_helper(
        "_a=Depends(require_scope('x'))",
        "return await _do_work(pool)",
        _ASYNC_ACQUIRING_HELPER,
    )
    assert guard.scan_source("synthetic.py", src) == []


def test_helper_taking_the_request_connection_passes():
    helper = (
        "async def _do_work(conn):\n"
        "    return await asyncio.to_thread(conn.execute, 'SELECT 1')"
    )
    src = _route_with_helper(
        "user=Depends(require_role('admin')), db=Depends(get_db)",
        "return await _do_work(db)",
        helper,
    )
    assert guard.scan_source("synthetic.py", src) == []


@pytest.mark.parametrize(
    "handler_body",
    [
        "return await asyncio.wait_for(_do_work(pool), 5)",
        "return await asyncio.gather(_do_work(pool))",
        "return await asyncio.shield(_do_work(pool))",
        "return await asyncio.create_task(_do_work(pool))",
        "return await asyncio.ensure_future(_do_work(pool))",
    ],
)
def test_helper_nested_in_awaited_wrapper_is_followed(handler_body):
    """wait_for/gather/shield still run the helper within the request."""
    src = _route_with_helper(
        "user=Depends(require_role('admin'))",
        handler_body,
        _ASYNC_ACQUIRING_HELPER,
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any(
        "C-DBLHOLD-1" in v and "(in _do_work)" in v for v in violations
    ), (handler_body, violations)


@pytest.mark.parametrize(
    "handler_body",
    [
        "asyncio.create_task(_do_work(pool))\n    return 1",
        "asyncio.ensure_future(_do_work(pool))\n    return 1",
        "loop.create_task(_do_work(pool))\n    return 1",
        "create_task(_do_work(pool))\n    return 1",
        "background_tasks.add_task(_do_work, pool)\n    return 1",
        "background_tasks.add_task(_do_work(pool))\n    return 1",
    ],
)
def test_only_task_spawners_exempt_a_helper(handler_body):
    src = _route_with_helper(
        "user=Depends(require_role('admin'))",
        handler_body,
        _ASYNC_ACQUIRING_HELPER,
    )
    assert guard.scan_source("synthetic.py", src) == [], handler_body


def test_guarded_pool_fallback_in_helper_counts_fail_closed():
    """Acquisitions are counted unconditionally, even behind conn is None."""
    helper = (
        "async def _do_work(pool, conn=None):\n"
        "    if conn is None:\n"
        "        conn = await pool.get_connection_async()\n"
        "    return conn"
    )
    src = _route_with_helper(
        "user=Depends(require_role('admin')), db=Depends(get_db)",
        "return await _do_work(pool, conn=db)",
        helper,
    )
    violations = guard.scan_source("synthetic.py", src)
    assert any("C-DBLHOLD-1" in v and "(in _do_work)" in v for v in violations), violations
