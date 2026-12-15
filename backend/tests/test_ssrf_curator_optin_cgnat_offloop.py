"""Issue #1251: curator opt-in reaches the transport, CGNAT is blocked, and
DNS-resolving SSRF guards run off the event loop.

AC1-AC4: ``SSRFSafeTransport`` takes the curator's ``ALLOW_LOCAL_CURATOR``
predicate at the curator call sites (client ``propose`` and the
``/api/settings/curator/test`` route) without widening the default transport.
AC5: ``100.64.0.0/10`` (RFC 6598 shared address space) is blocked.
AC6-AC9: ``getaddrinfo`` from the curator guard and from on-demand
``LLMClient`` construction never runs on the event-loop thread.

Thread identity is asserted directly: the recording ``getaddrinfo`` notes
whether the calling thread has a running event loop (the loop thread does;
an ``asyncio.to_thread`` worker does not).
"""

from __future__ import annotations

import asyncio
import os
import socket
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from queue import Empty, Queue

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# CI installs requirements-ci.txt, which omits ``unstructured``; app.main
# imports it transitively (mirrors tests/test_settings_curator.py).
try:
    from unstructured.partition.auto import partition  # noqa: F401
except ImportError:
    import types

    _u = types.ModuleType("unstructured")
    _u.__path__ = []
    _u.partition = types.ModuleType("unstructured.partition")
    _u.partition.__path__ = []
    _u.partition.auto = types.ModuleType("unstructured.partition.auto")
    _u.partition.auto.partition = lambda *a, **k: []
    _u.chunking = types.ModuleType("unstructured.chunking")
    _u.chunking.__path__ = []
    _u.chunking.title = types.ModuleType("unstructured.chunking.title")
    _u.chunking.title.chunk_by_title = lambda *a, **k: []
    _u.documents = types.ModuleType("unstructured.documents")
    _u.documents.__path__ = []
    _u.documents.elements = types.ModuleType("unstructured.documents.elements")
    _u.documents.elements.Element = type("Element", (), {})
    sys.modules["unstructured"] = _u
    sys.modules["unstructured.partition"] = _u.partition
    sys.modules["unstructured.partition.auto"] = _u.partition.auto
    sys.modules["unstructured.chunking"] = _u.chunking
    sys.modules["unstructured.chunking.title"] = _u.chunking.title
    sys.modules["unstructured.documents"] = _u.documents
    sys.modules["unstructured.documents.elements"] = _u.documents.elements

from app.config import settings
from app.services.ssrf import URLBlocked, _is_blocked_address, assert_url_safe
from app.services.ssrf_transport import SSRFSafeTransport

_REAL_GETADDRINFO = socket.getaddrinfo
_CHAT_BODY = {"choices": [{"message": {"content": "ok"}}]}
_PUBLIC_IP = "93.184.216.34"


def _on_event_loop_thread() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class _ResolverRecorder:
    """``socket.getaddrinfo`` stand-in for a fixed host->IP map.

    Records ``(host, called_on_event_loop_thread)`` for every mapped host and
    delegates unmapped hosts to the real resolver.
    """

    def __init__(self, mapping: dict[str, str]):
        self.mapping = mapping
        self.calls: list[tuple[str, bool]] = []
        self._lock = threading.Lock()

    def __call__(self, host, port, *args, **kwargs):
        if host not in self.mapping:
            return _REAL_GETADDRINFO(host, port, *args, **kwargs)
        with self._lock:
            self.calls.append((host, _on_event_loop_thread()))
        ip = self.mapping[host]
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port or 80))]

    def on_loop(self) -> list[str]:
        return [h for h, on_loop in self.calls if on_loop]

    def hosts(self) -> set[str]:
        return {h for h, _ in self.calls}


@pytest.fixture(autouse=True)
def _fresh_curator_breakers():
    """Isolate the module-level curator breaker registry per test, as the
    sibling curator suites do (test_o05b, test_o05c)."""
    from app.services import wiki_curator_client as wcc

    wcc._reset_shared_breakers()
    yield
    wcc._reset_shared_breakers()


@pytest.fixture
def resolver(monkeypatch):
    def _install(mapping: dict[str, str]) -> _ResolverRecorder:
        rec = _ResolverRecorder(mapping)
        monkeypatch.setattr(socket, "getaddrinfo", rec)
        return rec

    return _install


@pytest.fixture
def no_opt_ins(monkeypatch):
    """Neither opt-in set: env keys absent and the .env-backed fields off."""
    monkeypatch.delenv("ALLOW_LOCAL_SERVICES", raising=False)
    monkeypatch.delenv("ALLOW_LOCAL_CURATOR", raising=False)
    monkeypatch.setattr(settings, "allow_local_services", False)
    monkeypatch.setattr(settings, "allow_local_curator", False)


@pytest.fixture
def curator_opt_in_only(no_opt_ins, monkeypatch):
    monkeypatch.setenv("ALLOW_LOCAL_CURATOR", "1")


@pytest.fixture
def inner_transport(monkeypatch):
    """Stub the wrapped ``httpx.AsyncHTTPTransport`` so no socket opens.

    Returns the list of requests that reached it.
    """
    seen: list[httpx.Request] = []

    async def _handle(self, request):
        seen.append(request)
        return httpx.Response(200, json=_CHAT_BODY, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _handle)
    return seen


# ---------------------------------------------------------------------------
# AC1-AC4: the curator opt-in reaches the curator transport only.
# ---------------------------------------------------------------------------


async def test_curator_propose_honors_allow_local_curator(
    curator_opt_in_only, inner_transport, resolver
):
    from app.services.wiki_curator_client import CuratorClient

    rec = resolver({"curator.loopback.test": "127.0.0.1"})
    client = CuratorClient(base_url="http://curator.loopback.test:8080", model="m")

    text = await client.propose([{"role": "user", "content": "hi"}])

    assert text == "ok"
    assert len(inner_transport) == 1
    assert str(inner_transport[0].url) == (
        "http://curator.loopback.test:8080/v1/chat/completions"
    )
    # Both the upfront guard and the transport re-resolution saw loopback.
    assert len(rec.calls) == 2


async def test_curator_optin_does_not_open_default_transport(
    curator_opt_in_only, inner_transport
):
    from app.services.curator_ssrf import local_curator_opt_in_enabled

    request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")

    with pytest.raises(URLBlocked):
        await SSRFSafeTransport().handle_async_request(request)
    assert inner_transport == []

    # Same environment, curator-scoped transport: the opt-in applies there.
    curator_transport = SSRFSafeTransport(opt_in_enabled=local_curator_opt_in_enabled)
    response = await curator_transport.handle_async_request(request)
    assert response.status_code == 200
    assert len(inner_transport) == 1


async def test_curator_transport_blocks_loopback_without_optin(
    no_opt_ins, inner_transport, resolver
):
    from app.services.curator_ssrf import local_curator_opt_in_enabled

    resolver({"curator.loopback.test": "127.0.0.1"})
    transport = SSRFSafeTransport(opt_in_enabled=local_curator_opt_in_enabled)

    for url in (
        "http://127.0.0.1:9/v1/chat/completions",
        "http://curator.loopback.test:9/v1/chat/completions",
    ):
        with pytest.raises(URLBlocked):
            await transport.handle_async_request(httpx.Request("POST", url))
    assert inner_transport == []


# ---------------------------------------------------------------------------
# AC5: RFC 6598 shared address space.
# ---------------------------------------------------------------------------


def test_cgnat_shared_address_space_blocked(no_opt_ins, resolver):
    for ip in ("100.64.0.1", "100.127.255.254", "::ffff:100.64.0.1"):
        assert _is_blocked_address(ip) is True, ip
    for ip in ("100.63.255.255", "100.128.0.0", "::ffff:100.128.0.0"):
        assert _is_blocked_address(ip) is False, ip

    resolver({"cgnat.host.test": "100.64.0.1", "edge.host.test": "100.128.0.0"})
    with pytest.raises(URLBlocked, match="ALLOW_LOCAL_SERVICES=1"):
        assert_url_safe("http://cgnat.host.test/")
    with pytest.raises(URLBlocked):
        assert_url_safe("http://100.127.255.254/")
    # Just outside the range stays public.
    assert_url_safe("http://edge.host.test/")
    assert_url_safe("http://100.63.255.255/")


# ---------------------------------------------------------------------------
# AC6, AC8, AC9: no getaddrinfo on the event-loop thread.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["propose", "test_connection"])
async def test_curator_client_resolves_dns_off_loop(
    method, no_opt_ins, inner_transport, resolver
):
    from app.services.wiki_curator_client import CuratorClient

    rec = resolver({"curator.public.test": _PUBLIC_IP})
    client = CuratorClient(base_url="http://curator.public.test:8080", model="m")

    if method == "propose":
        assert await client.propose([{"role": "user", "content": "hi"}]) == "ok"
    else:
        result = await client.test_connection()
        assert result.ok is True, result.error

    assert len(inner_transport) == 1
    assert rec.hosts() == {"curator.public.test"}
    assert rec.on_loop() == [], rec.calls


@pytest.fixture
def draft_endpoints(monkeypatch):
    for field, value in {
        "llm_topology": "split",
        "ollama_chat_url": "http://thinking.dns.test:8080",
        "chat_model": "m-thinking",
        "editorial_chat_url": "http://editorial.dns.test:8080",
        "editorial_chat_model": "m-editorial",
        "instant_chat_url": "http://instant.dns.test:8080",
        "instant_chat_model": "m-instant",
        "draft_allowed_model_origins": [
            "http://thinking.dns.test:8080",
            "http://editorial.dns.test:8080",
            "http://instant.dns.test:8080",
        ],
    }.items():
        monkeypatch.setattr(settings, field, value)


@pytest.fixture
def stub_llm_io(monkeypatch):
    from app.services import llm_client

    async def _start(self):
        self._owner_loop = asyncio.get_running_loop()

    async def _stream(self, messages, **kwargs):
        yield "draft text"

    async def _completion(self, messages, **kwargs):
        return "pong"

    async def _close(self):
        return None

    monkeypatch.setattr(llm_client.LLMClient, "start", _start)
    monkeypatch.setattr(llm_client.LLMClient, "chat_completion_stream", _stream)
    monkeypatch.setattr(llm_client.LLMClient, "chat_completion", _completion)
    monkeypatch.setattr(llm_client.LLMClient, "close", _close)


@pytest.mark.parametrize(
    "mode,host",
    [
        ("editorial", "editorial.dns.test"),
        ("instant", "instant.dns.test"),
        ("thinking", "thinking.dns.test"),
    ],
)
async def test_draft_client_construction_resolves_dns_off_loop(
    mode, host, no_opt_ins, draft_endpoints, stub_llm_io, resolver
):
    from app.services.draft_pipeline import _default_complete

    rec = resolver(
        {
            "editorial.dns.test": _PUBLIC_IP,
            "instant.dns.test": _PUBLIC_IP,
            "thinking.dns.test": _PUBLIC_IP,
        }
    )

    result = await _default_complete(
        "prompt", logical_mode=mode, temperature=0.0, sensitive=False
    )

    assert result.text == "draft text"
    # The mode's own endpoint was resolved (the constructor's SSRF guard).
    assert host in rec.hosts(), rec.calls
    assert rec.on_loop() == [], rec.calls


async def test_health_check_client_construction_resolves_dns_off_loop(
    no_opt_ins, stub_llm_io, resolver, monkeypatch
):
    from app.services.llm_health import LLMHealthChecker

    monkeypatch.setattr(settings, "ollama_chat_url", "http://health.dns.test:8080")
    monkeypatch.setattr(settings, "chat_model", "m-health")
    rec = resolver({"health.dns.test": _PUBLIC_IP})

    result = await LLMHealthChecker(timeout=2.0).check_chat()

    assert result == {"ok": True, "error": None}
    assert rec.hosts() == {"health.dns.test"}
    assert rec.on_loop() == [], rec.calls


# ---------------------------------------------------------------------------
# AC2, AC7: the admin curator test route.
# ---------------------------------------------------------------------------


class _SimplePool:
    def __init__(self, db_path):
        self.db_path = db_path
        self._pool = Queue(maxsize=5)
        self._closed = False

    def get_connection(self):
        if self._closed:
            raise RuntimeError("Pool closed")
        try:
            return self._pool.get_nowait()
        except Empty:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            return conn

    def release_connection(self, conn):
        if self._closed:
            conn.close()
            return
        try:
            self._pool.put_nowait(conn)
        except Exception:
            conn.close()

    def close_all(self):
        self._closed = True
        while True:
            try:
                self._pool.get_nowait().close()
            except Empty:
                break


@pytest.fixture
def admin_client(monkeypatch):
    """TestClient on the real app with a seeded admin (test_settings_curator shape)."""
    from fastapi.testclient import TestClient

    from app.api.deps import get_db, get_db_pool
    from app.main import app
    from app.models.database import _pool_cache, _pool_cache_lock, run_migrations
    from app.services.auth_service import create_access_token, hash_password

    tmp = tempfile.mkdtemp()
    monkeypatch.setattr(settings, "data_dir", Path(tmp))
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(
        settings,
        "jwt_secret_key",
        "test-secret-key-for-testing-at-least-32-chars-long",
    )
    for field in ("wiki_llm_curator_url", "wiki_llm_curator_model"):
        monkeypatch.setattr(settings, field, getattr(settings, field))

    with _pool_cache_lock:
        for _, p in list(_pool_cache.items()):
            p.close_all()
        _pool_cache.clear()

    db = str(Path(tmp) / "app.db")
    run_migrations(db)
    pool = _SimplePool(db)

    def override_db():
        conn = pool.get_connection()
        try:
            yield conn
        finally:
            pool.release_connection(conn)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_db_pool] = lambda: pool

    conn = pool.get_connection()
    try:
        conn.execute("DELETE FROM users WHERE id != 0")
        conn.execute(
            "INSERT INTO users (id, username, hashed_password, full_name, role, is_active) "
            "VALUES (1, 'admin1', ?, 'Admin', 'admin', 1)",
            (hash_password("pw"),),
        )
        conn.commit()
    finally:
        pool.release_connection(conn)

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {create_access_token(1, 'admin1', 'admin')}"}
    try:
        yield client, headers
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_db_pool, None)
        with _pool_cache_lock:
            for _, p in list(_pool_cache.items()):
                p.close_all()
            _pool_cache.clear()
        pool.close_all()
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)


def test_curator_test_route_honors_allow_local_curator(
    curator_opt_in_only, inner_transport, admin_client
):
    client, headers = admin_client

    r = client.post(
        "/api/settings/curator/test",
        headers=headers,
        json={"url": "http://127.0.0.1:11434", "model": "qwen"},
    )

    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ok"] is True, out
    assert out["error"] is None
    assert out["model"] == "qwen"
    assert len(inner_transport) == 1
    assert str(inner_transport[0].url) == "http://127.0.0.1:11434/v1/chat/completions"


def test_curator_test_route_resolves_dns_off_loop(
    no_opt_ins, inner_transport, resolver, admin_client
):
    client, headers = admin_client
    rec = resolver({"curator.route.test": _PUBLIC_IP})

    r = client.post(
        "/api/settings/curator/test",
        headers=headers,
        json={"url": "http://curator.route.test:8080", "model": "qwen"},
    )

    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True, r.json()
    assert len(inner_transport) == 1
    assert rec.hosts() == {"curator.route.test"}
    assert rec.on_loop() == [], rec.calls
