"""Benchmark non-streaming JSON /api/chat latency against the FastAPI app.

Targets FR-007. The workload uses a mocked model, a temporary SQLite
database, and no shared admission or telemetry. Use a valid app
configuration for the initial import.

Run:
    python scripts/benchmark_chat_queries.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Callable
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tests"))

try:
    import lancedb  # noqa: F401
except ImportError:
    import types

    sys.modules["lancedb"] = types.ModuleType("lancedb")

try:
    import httpx
except ImportError as exc:  # pragma: no cover - runtime guard
    raise SystemExit("httpx is required for the benchmark script") from exc

from _db_pool import SimpleConnectionPool  # noqa: E402

from app.api.deps import (  # noqa: E402
    get_current_active_user,
    get_db,
    get_evaluate_policy,
    get_rag_engine,
    get_vector_store,
)
from app.config import settings  # noqa: E402
from app.limiter import limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.security import csrf_protect  # noqa: E402
from app.services import admission, telemetry  # noqa: E402
from app.services.auth_service import create_access_token  # noqa: E402

DEFAULT_CONCURRENCY_LEVELS = [5, 10, 20]
DEFAULT_ITERATIONS = 1
DEFAULT_WARMUP = 1


def _percentile(sorted_values: list[float], percentile: float) -> float:
    if not sorted_values:
        return 0.0
    index = (len(sorted_values) - 1) * (percentile / 100.0)
    lower = int(index)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = index - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


def _report(label: str, latencies: list[float], failed: int = 0) -> None:
    print(f"Concurrent users: {label}")
    print(f"  Attempted: {len(latencies) + failed}, successful: {len(latencies)}, failed: {failed}")
    if failed or not latencies:
        print("  INVALID: one or more requests failed or no samples succeeded")
    if not latencies:
        return
    sorted_latencies = sorted(latencies)
    print(f"  p50: {_percentile(sorted_latencies, 50):.3f}s")
    print(f"  p95: {_percentile(sorted_latencies, 95):.3f}s")
    print(f"  p99: {_percentile(sorted_latencies, 99):.3f}s")


async def _send_chat_request(
    client: httpx.AsyncClient,
    token: str,
    message: str,
) -> float:
    start = time.perf_counter()
    response = await client.post(
        "/api/chat",
        json={"message": message, "history": [], "vault_id": 10, "mode": "thinking", "stream": False},
        headers={"Authorization": f"Bearer {token}"},
    )
    elapsed = time.perf_counter() - start
    response.raise_for_status()
    return elapsed


async def _warmup(client: httpx.AsyncClient, token: str, count: int) -> None:
    for index in range(count):
        await _send_chat_request(client, token, f"warmup-{index}")


def _failure_reason(error: BaseException) -> str:
    name = type(error).__name__
    if isinstance(error, httpx.HTTPStatusError):
        return f"{name}, HTTP {error.response.status_code}"
    return name


async def _run_concurrent(
    client: httpx.AsyncClient,
    token: str,
    concurrency: int,
    iterations: int,
) -> tuple[list[float], int]:
    latencies: list[float] = []
    failed = 0
    for iteration in range(iterations):
        results = await asyncio.gather(
            *(
                _send_chat_request(client, token, f"concurrent-{concurrency}-{iteration}-{index}")
                for index in range(concurrency)
            ),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            failed += len(errors)
            print(f"  WARNING: {len(errors)}/{concurrency} request(s) failed ({_failure_reason(errors[0])})")
        latencies.extend(result for result in results if isinstance(result, float))
    return latencies, failed


def _setup_app() -> tuple[str, SimpleConnectionPool, Path, Callable[[], None]]:
    with ExitStack() as cleanup:
        temp_dir = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        token, pool = _configure_app(temp_dir, cleanup)
        return token, pool, temp_dir, cleanup.pop_all().close


def _configure_app(temp_dir: Path, cleanup: ExitStack) -> tuple[str, SimpleConnectionPool]:
    cleanup.enter_context(patch.multiple(
        settings,
        data_dir=temp_dir,
        jwt_secret_key=os.urandom(32).hex(),
        users_enabled=False,
        ollama_chat_url="http://benchmark.invalid",
        chat_model="benchmark",
        telemetry_enabled=False,
    ))
    cleanup.enter_context(patch.dict(app.dependency_overrides))
    cleanup.enter_context(patch.multiple(
        telemetry,
        _singleton=telemetry.Telemetry(enabled=False),
        _tracer=None,
        _tracer_resolved=False,
    ))
    cleanup.enter_context(patch.object(
        admission,
        "_controller",
        admission.AdmissionController(budgets={}, class_budgets={}, enabled=False),
    ))

    db_path = temp_dir / "app.db"

    from app.models.database import _pool_cache, _pool_cache_lock

    def _close_benchmark_pools() -> None:
        with _pool_cache_lock:
            pool = _pool_cache.pop(str(db_path), None)
        if pool is not None:
            pool.close_all()

    cleanup.callback(_close_benchmark_pools)

    from app.models.database import init_db, run_migrations

    init_db(str(db_path))
    run_migrations(str(db_path))
    connection_pool = SimpleConnectionPool(str(db_path))
    cleanup.callback(connection_pool.close_all)

    def override_get_db():
        conn = connection_pool.get_connection()
        try:
            yield conn
        finally:
            connection_pool.release_connection(conn)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[csrf_protect] = lambda: "benchmark-csrf"
    app.dependency_overrides[get_current_active_user] = lambda: {
        "id": 1,
        "username": "benchmark-user",
        "full_name": "Benchmark User",
        "role": "superadmin",
        "is_active": True,
        "must_change_password": False,
    }

    async def _allow_policy(principal, resource_type, resource_id, action):
        return True

    app.dependency_overrides[get_evaluate_policy] = lambda: _allow_policy

    mock_vector_store = MagicMock()
    mock_vector_store.db = MagicMock()
    from types import SimpleNamespace
    # list_tables() returns ListTablesResponse (.tables/.page_token); the
    # deprecated table_names() call was removed from production (#754).
    mock_vector_store.db.list_tables = AsyncMock(
        return_value=SimpleNamespace(tables=["chunks"], page_token=None)
    )
    mock_vector_store.db.open_table = AsyncMock(return_value=MagicMock())
    app.dependency_overrides[get_vector_store] = lambda: mock_vector_store

    mock_rag_engine = MagicMock()

    async def _fake_query(*args, **kwargs):
        yield {"type": "content", "content": "ok"}
        yield {"type": "done", "sources": [], "memories_used": [], "wiki_used": [], "kms_used": []}

    mock_rag_engine.query = _fake_query
    app.dependency_overrides[get_rag_engine] = lambda: mock_rag_engine

    conn = connection_pool.get_connection()
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT OR IGNORE INTO users (id, username, hashed_password, full_name, role, is_active) "
            "VALUES (1,'benchmark-user','benchmark-hash','Benchmark User','superadmin',1)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO vaults (id, name, description) VALUES (10,'Benchmark Vault','benchmark')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO vault_members (vault_id, user_id, permission, granted_by) "
            "VALUES (10,1,'admin',1)"
        )
        conn.commit()
    finally:
        connection_pool.release_connection(conn)

    token = create_access_token(1, "benchmark-user", "superadmin")

    def _noop_check(request, *args, **kwargs):
        request.state.view_rate_limit = []
        return None

    cleanup.enter_context(patch.object(limiter, "_check_request_limit", _noop_check))
    return token, connection_pool


async def _run_benchmark() -> int:
    print("Chat benchmark for non-streaming JSON /api/chat")
    token, _, _, teardown = _setup_app()
    invalid = False
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            try:
                await _warmup(client, token, DEFAULT_WARMUP)
            except Exception as exc:
                print(f"INVALID: warmup failed ({_failure_reason(exc)})")
                return 1
            for concurrency in DEFAULT_CONCURRENCY_LEVELS:
                latencies, failed = await _run_concurrent(client, token, concurrency, DEFAULT_ITERATIONS)
                _report(str(concurrency), latencies, failed)
                invalid = invalid or bool(failed) or not latencies
    finally:
        teardown()
    return int(invalid)


def main() -> int:
    return asyncio.run(_run_benchmark())


if __name__ == "__main__":
    raise SystemExit(main())
