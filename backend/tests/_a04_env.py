"""Shared route-test environment for the A04 memory acceptance tests."""

import os
import shutil
import sys
import tempfile
import types
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest
from _db_pool import SimpleConnectionPool
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

CSRF_TEST_POLICY = "naive"


@contextmanager
def stub_optional_modules():
    """Temporarily supply missing optional dependencies for application imports."""
    with pytest.MonkeyPatch.context() as stubs:
        for name in ("lancedb", "pyarrow"):
            if name not in sys.modules:
                try:
                    __import__(name)
                except ImportError:
                    stubs.setitem(sys.modules, name, types.ModuleType(name))

        try:
            from unstructured.partition.auto import partition  # noqa: F401
        except Exception:
            unstructured = types.ModuleType("unstructured")
            unstructured.__path__ = []
            unstructured.partition = types.ModuleType("unstructured.partition")
            unstructured.partition.__path__ = []
            unstructured.partition.auto = types.ModuleType("unstructured.partition.auto")
            unstructured.partition.auto.partition = lambda *args, **kwargs: []
            unstructured.chunking = types.ModuleType("unstructured.chunking")
            unstructured.chunking.__path__ = []
            unstructured.chunking.title = types.ModuleType("unstructured.chunking.title")
            unstructured.chunking.title.chunk_by_title = lambda *args, **kwargs: []
            unstructured.documents = types.ModuleType("unstructured.documents")
            unstructured.documents.__path__ = []
            unstructured.documents.elements = types.ModuleType("unstructured.documents.elements")
            unstructured.documents.elements.Element = type("Element", (), {})
            for module in (
                unstructured,
                unstructured.partition,
                unstructured.partition.auto,
                unstructured.chunking,
                unstructured.chunking.title,
                unstructured.documents,
                unstructured.documents.elements,
            ):
                stubs.setitem(sys.modules, module.__name__, module)

        yield


with stub_optional_modules():
    from app.main import app
    from app.models.database import SQLiteConnectionPool, init_db, run_migrations
    from app.services.memory_store import MemoryStore


class RouteEnv:
    """Per-test temporary database, clients, and route dependency overrides."""

    def __init__(self):
        self._cleanup = ExitStack()
        try:
            self._initialize()
        except BaseException as setup_error:
            try:
                self.close()
            except BaseException as cleanup_error:
                setup_error.add_note(f"RouteEnv cleanup also failed: {cleanup_error!r}")
            raise

    def _initialize(self):
        from app.api.deps import (
            get_current_active_user,
            get_db,
            get_evaluate_policy,
            get_memory_store,
        )
        from app.security import csrf_protect

        self.temp_dir = tempfile.mkdtemp()
        self._cleanup.callback(shutil.rmtree, self.temp_dir)
        self.db_path = str(Path(self.temp_dir) / "test.db")
        init_db(self.db_path)
        run_migrations(self.db_path)

        self.store_pool = SQLiteConnectionPool(self.db_path, max_size=2)
        self._cleanup.callback(self.store_pool.close_all)
        self.store = MemoryStore(pool=self.store_pool)
        self.pool = SimpleConnectionPool(self.db_path)
        self._cleanup.callback(self.pool.close_all)
        self.client = TestClient(app)
        self._cleanup.callback(self.client.close)
        self.quiet_client = TestClient(app, raise_server_exceptions=False)
        self._cleanup.callback(self.quiet_client.close)

        def override_get_db():
            conn = self.pool.get_connection()
            try:
                yield conn
            finally:
                self.pool.release_connection(conn)

        async def allow_policy(user, resource_type, resource_id, action):
            return True

        overrides = {
            get_db: override_get_db,
            get_memory_store: lambda: self.store,
            get_current_active_user: lambda: {
                "id": 0,
                "username": "admin",
                "role": "superadmin",
                "is_active": 1,
                "must_change_password": 0,
            },
            get_evaluate_policy: lambda: allow_policy,
            csrf_protect: lambda: "test-csrf-token",
        }
        scoped = self._cleanup.enter_context(pytest.MonkeyPatch.context())
        for dependency, override in overrides.items():
            scoped.setitem(app.dependency_overrides, dependency, override)

        self.execute("INSERT OR IGNORE INTO vaults (id, name, description) VALUES (1, 'V1', '')")

    def execute(self, sql, params=()):
        conn = self.pool.get_connection()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            self.pool.release_connection(conn)

    def fetch_row(self, sql, params=()):
        conn = self.pool.get_connection()
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            self.pool.release_connection(conn)

    def create_memory(self, content, **extra):
        response = self.client.post(
            "/api/memories", json={"content": content, "vault_id": 1, **extra}
        )
        assert response.status_code == 200, response.text
        return int(response.json()["id"])

    def close(self):
        self._cleanup.close()
