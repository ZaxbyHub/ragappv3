"""Issue #1245 — reject unsafe persisted settings values and keep startup
alive on a bad embedding endpoint.

Pins, end to end through the real routes/replay/lifespan helpers:

* AC1  — PUT /api/settings rejects an empty/whitespace ``ollama_embedding_url``
  (422, no ``settings_kv`` row), while the chat lanes keep ``""`` as
  "unconfigured".
* AC2  — startup replay skips a persisted empty ``ollama_embedding_url`` and
  keeps the pre-replay value (rows written before the AC1 guard existed).
* AC3  — ``lifespan._create_embedding_service`` degrades instead of raising
  when ``EmbeddingService()`` fails (empty URL -> ``EmbeddingError``,
  unresolvable host -> ``URLBlocked``) and records
  ``app.state.embedding_config_ok``.
* AC4  — /api/healthz reports ``"embedding endpoint misconfigured at startup"``
  (503) while the flag is False and the endpoint is still unusable.
* AC5/AC6 — ``vector_metric`` accepts only LanceDB metrics (aliases
  canonicalized) on PUT, ``Settings`` construction and replay.
* AC7  — a PUT that breaks the embedding probe-shape budget is a 422.
* AC8  — ``reranker_model`` gets the model-name validation (PUT + Settings).
* AC9  — ``Settings`` rejects non-positive multimodal limits.
* AC14 — saving a valid embedding URL clears the startup-degraded readiness.
"""

import asyncio
import json
import logging
import os
import socket
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

CSRF_TEST_POLICY = "naive"  # harness sends no token header; declared for tests/conftest.py

# Stub missing optional dependencies (same defensive pattern as test_settings.py)
try:
    import lancedb  # noqa: F401
except ImportError:
    sys.modules["lancedb"] = types.ModuleType("lancedb")

try:
    import pyarrow  # noqa: F401
except ImportError:
    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

try:
    from unstructured.partition.auto import partition  # noqa: F401
except ImportError:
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

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402

TEST_DATA_DIR = tempfile.mkdtemp()
TEST_DB_PATH = Path(TEST_DATA_DIR) / "test.db"

from app.models.database import init_db  # noqa: E402

init_db(str(TEST_DB_PATH))

from app import lifespan as lifespan_mod  # noqa: E402
from app.config import Settings, settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.embeddings import EmbeddingService  # noqa: E402

MISCONFIGURED_ISSUE = "embedding endpoint misconfigured at startup"
# Literal public IP: assert_url_safe short-circuits DNS for IP literals and
# a public address passes the private-range guard without network access.
VALID_EMBEDDING_URL = "http://8.8.8.8:8080/v1/embeddings"
UNRESOLVABLE_EMBEDDING_URL = "http://embed-not-up.invalid:8080/v1/embeddings"
# IDNA encoding rejects a label longer than 63 characters before any DNS call.
OVERLONG_LABEL_EMBEDDING_URL = "http://" + "a" * 70 + ".example:8080/v1/embeddings"

MULTIMODAL_LIMIT_FIELDS = (
    "multimodal_timeout_seconds",
    "multimodal_concurrency",
    "multimodal_max_assets_per_batch",
    "multimodal_max_asset_bytes",
    "multimodal_max_total_payload_bytes",
    "multimodal_max_pixels",
    "multimodal_max_attempts",
)


# ── helpers ──────────────────────────────────────────────────────────────


def _settings_kv_row(key: str):
    conn = sqlite3.connect(str(TEST_DB_PATH))
    try:
        return conn.execute(
            "SELECT value FROM settings_kv WHERE key = ?", (key,)
        ).fetchone()
    finally:
        conn.close()


def _error_locs(exc: ValidationError) -> list:
    return [err["loc"] for err in exc.errors()]


@pytest.fixture(autouse=True)
def _reset_embedding_recheck_cache():
    """Module-level healthz re-check cache (issue #1245): reset before and
    after every test so a cached result never leaks between tests."""
    from app.api.routes import health as health_module

    def _reset():
        health_module._embedding_recheck_cache.update(
            url=None, ts=0.0, unusable=True
        )

    _reset()
    yield
    _reset()


def _fail_dns(monkeypatch):
    """Make every hostname resolution fail (a compose service still starting)."""

    def _gaierror(*_args, **_kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _gaierror)


@pytest.fixture
def admin_client(monkeypatch):
    """Admin-authenticated client on the real app with a temp settings DB.

    Every settings field is snapshotted and restored, and settings_kv is
    emptied on teardown (same hygiene as test_b06_settings_identity_readiness_hook).
    """
    from app.api.deps import get_db
    from app.models.database import get_pool

    snapshot = {name: getattr(settings, name) for name in type(settings).model_fields}
    monkeypatch.setattr(settings, "users_enabled", False)
    test_pool = get_pool(str(TEST_DB_PATH))

    def override_get_db():
        conn = test_pool.get_connection()
        try:
            yield conn
        finally:
            test_pool.release_connection(conn)

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    client.headers.update({"Authorization": f"Bearer {settings.admin_secret_token}"})
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_db, None)
        for name, value in snapshot.items():
            setattr(settings, name, value)
        conn = test_pool.get_connection()
        try:
            conn.execute("DELETE FROM settings_kv")
            conn.commit()
        finally:
            test_pool.release_connection(conn)


_HEALTH_STATE_ATTRS = (
    "db_pool",
    "migrations_ok",
    "upload_migration_ok",
    "vector_store",
    "embedding_service",
    "maintenance_service",
    "embedding_config_ok",
)


@pytest.fixture
def healthy_app_state():
    """Put every other /api/healthz component in its healthy configuration so
    a 503 is attributable to the embedding-config signal alone; restore the
    real app.state afterwards."""
    sentinel = object()
    saved = {name: getattr(app.state, name, sentinel) for name in _HEALTH_STATE_ATTRS}
    app.state.db_pool = types.SimpleNamespace(recent_capacity_wait=lambda: False)
    app.state.migrations_ok = True
    app.state.upload_migration_ok = True
    app.state.vector_store = types.SimpleNamespace(table=object(), _ready=True)
    app.state.embedding_service = object()
    app.state.maintenance_service = None
    if hasattr(app.state, "embedding_config_ok"):
        del app.state.embedding_config_ok
    try:
        yield app.state
    finally:
        for name, value in saved.items():
            if value is sentinel:
                if hasattr(app.state, name):
                    delattr(app.state, name)
            else:
                setattr(app.state, name, value)


def _seed_replay_db(tmp_path: Path, rows: dict) -> Path:
    db_path = tmp_path / "settings_kv.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    for key, value in rows.items():
        conn.execute(
            "INSERT INTO settings_kv (key, value) VALUES (?, ?)", (key, value)
        )
    conn.commit()
    conn.close()
    return db_path


# ── AC1 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("empty_url", ["", "   ", "\t \n"])
def test_put_rejects_empty_embedding_url(admin_client, empty_url):
    before = settings.ollama_embedding_url

    resp = admin_client.put("/api/settings", json={"ollama_embedding_url": empty_url})

    assert resp.status_code == 422, resp.text
    assert "Embedding URL must not be empty" in resp.text
    assert _settings_kv_row("ollama_embedding_url") is None
    assert settings.ollama_embedding_url == before

    # The split is embedding-only: the chat lanes keep "" as "unconfigured".
    from app.api.routes.settings import SettingsUpdate

    update = SettingsUpdate(ollama_chat_url=empty_url, instant_chat_url=empty_url)
    assert update.ollama_chat_url == ""
    assert update.instant_chat_url == ""


# ── AC2 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("persisted", [json.dumps(""), json.dumps("   ")])
def test_replay_skips_empty_embedding_url(tmp_path, monkeypatch, caplog, persisted):
    monkeypatch.setattr(settings, "ollama_embedding_url", VALID_EMBEDDING_URL)
    monkeypatch.setattr(settings, "reranker_top_n", 5)
    db_path = _seed_replay_db(
        tmp_path,
        {"ollama_embedding_url": persisted, "reranker_top_n": json.dumps(7)},
    )

    with caplog.at_level(logging.WARNING, logger="app.lifespan"):
        lifespan_mod._load_persisted_settings(str(db_path))

    assert settings.ollama_embedding_url == VALID_EMBEDDING_URL
    # The skip is targeted: a valid sibling row still replays.
    assert settings.reranker_top_n == 7
    assert any(
        "ollama_embedding_url" in record.getMessage() for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


# ── AC3 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("case", "url", "expected_ok"),
    [
        ("empty-url-EmbeddingError", "", False),
        ("unresolvable-host-URLBlocked", UNRESOLVABLE_EMBEDDING_URL, False),
        ("valid-url", VALID_EMBEDDING_URL, True),
    ],
)
def test_startup_degrades_on_unusable_embedding_url(
    monkeypatch, caplog, case, url, expected_ok
):
    monkeypatch.setattr(settings, "ollama_embedding_url", url)
    monkeypatch.setattr(settings, "redis_url", "")
    _fail_dns(monkeypatch)
    # The default constructor's fail-fast contract is unchanged (AC12).
    if not expected_ok:
        with pytest.raises(Exception) as default_exc:
            EmbeddingService()
        assert type(default_exc.value).__name__ in ("EmbeddingError", "URLBlocked")

    fresh_app = FastAPI()
    with caplog.at_level(logging.ERROR, logger="app.lifespan"):
        service = lifespan_mod._create_embedding_service(fresh_app)
    try:
        assert isinstance(service, EmbeddingService)
        assert fresh_app.state.embedding_config_ok is expected_ok
        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        if expected_ok:
            assert error_records == []
        else:
            assert error_records, "degrading must be logged at ERROR"
            # No URL echo (it may carry an internal hostname).
            for record in error_records:
                assert "embed-not-up" not in record.getMessage()
            # The degraded service fails per request, not at startup.
            from app.services.embeddings import EmbeddingError

            if url == "":
                with pytest.raises(EmbeddingError):
                    service._resolved_url_and_mode()
    finally:
        asyncio.run(service.close())


def test_startup_degrades_on_idna_unencodable_embedding_host(monkeypatch, caplog):
    # Real getaddrinfo: IDNA encoding fails before any DNS lookup, so this
    # needs no network and exercises the guard's UnicodeError path.
    monkeypatch.setattr(settings, "ollama_embedding_url", OVERLONG_LABEL_EMBEDDING_URL)
    monkeypatch.setattr(settings, "redis_url", "")
    fresh_app = FastAPI()
    with caplog.at_level(logging.ERROR, logger="app.lifespan"):
        service = lifespan_mod._create_embedding_service(fresh_app)
    try:
        assert isinstance(service, EmbeddingService)
        assert fresh_app.state.embedding_config_ok is False
        assert "a" * 70 not in caplog.text
    finally:
        asyncio.run(service.close())


# ── AC4 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "case", ["empty-url", "unresolvable-host", "flag-absent-inert"]
)
def test_readiness_reports_embedding_config_error(
    healthy_app_state, monkeypatch, case
):
    client = TestClient(app)
    if case == "empty-url":
        monkeypatch.setattr(settings, "ollama_embedding_url", "")
        healthy_app_state.embedding_config_ok = False
    elif case == "unresolvable-host":
        monkeypatch.setattr(settings, "ollama_embedding_url", UNRESOLVABLE_EMBEDDING_URL)
        _fail_dns(monkeypatch)
        healthy_app_state.embedding_config_ok = False
    else:
        # Attribute absent (older state / lifespan not run): stays inert,
        # even with an unusable URL configured.
        monkeypatch.setattr(settings, "ollama_embedding_url", "")

    resp = client.get("/api/healthz")

    if case == "flag-absent-inert":
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"status": "ok"}
        return
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["issues"] == [MISCONFIGURED_ISSUE]
    assert healthy_app_state.embedding_config_ok is False


# ── AC5 ──────────────────────────────────────────────────────────────────


def test_put_vector_metric_enum_and_aliases(admin_client, monkeypatch):
    monkeypatch.setattr(settings, "vector_metric", "cosine")

    for bogus in ("bogus", "hamming", "", "COSINE"):
        resp = admin_client.put("/api/settings", json={"vector_metric": bogus})
        assert resp.status_code == 422, (bogus, resp.text)
        assert "vector_metric" in resp.text
        assert _settings_kv_row("vector_metric") is None
        assert settings.vector_metric == "cosine"

    for alias, canonical in (("euclidean", "l2"), ("dot_product", "dot"), ("cosine", "cosine")):
        resp = admin_client.put("/api/settings", json={"vector_metric": alias})
        assert resp.status_code == 200, (alias, resp.text)
        assert resp.json()["vector_metric"] == canonical
        assert settings.vector_metric == canonical
        row = _settings_kv_row("vector_metric")
        assert row is not None and json.loads(row[0]) == canonical


# ── AC6 ──────────────────────────────────────────────────────────────────


def test_env_and_replay_reject_unknown_vector_metric(tmp_path, monkeypatch):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, vector_metric="bogus")
    assert ("vector_metric",) in _error_locs(exc.value)
    # Aliases keep working on the environment path.
    assert Settings(_env_file=None, vector_metric="euclidean").vector_metric == "l2"
    assert Settings(_env_file=None, vector_metric="dot_product").vector_metric == "dot"

    monkeypatch.setattr(settings, "vector_metric", "cosine")
    monkeypatch.setattr(settings, "reranker_top_n", 5)
    db_path = _seed_replay_db(
        tmp_path,
        {"vector_metric": json.dumps("bogus"), "reranker_top_n": json.dumps(9)},
    )
    lifespan_mod._load_persisted_settings(str(db_path))
    assert settings.vector_metric == "cosine"
    assert settings.reranker_top_n == 9


# ── AC7 ──────────────────────────────────────────────────────────────────


def test_put_rejects_batch_max_chars_below_probe_budget(admin_client, monkeypatch):
    monkeypatch.setattr(settings, "embedding_probe_batch_count", 16)
    # probe budget 16 x 2000 = 32000
    monkeypatch.setattr(settings, "embedding_probe_batch_chars", 2000)
    monkeypatch.setattr(settings, "embedding_batch_max_chars", 131072)

    resp = admin_client.put("/api/settings", json={"embedding_batch_max_chars": 8192})

    assert resp.status_code == 422, resp.text
    assert (
        "embedding_probe_batch_count * embedding_probe_batch_chars must "
        "be <= embedding_batch_max_chars"
    ) in resp.text
    assert _settings_kv_row("embedding_batch_max_chars") is None
    assert settings.embedding_batch_max_chars == 131072

    # The boundary (budget == max chars) is coherent and accepted.
    resp = admin_client.put("/api/settings", json={"embedding_batch_max_chars": 32000})
    assert resp.status_code == 200, resp.text
    assert settings.embedding_batch_max_chars == 32000
    assert json.loads(_settings_kv_row("embedding_batch_max_chars")[0]) == 32000


# ── AC8 ──────────────────────────────────────────────────────────────────


def test_reranker_model_name_validated(admin_client):
    before = settings.reranker_model

    for bad in ("", "   ", "a" * 257, "a\x00b", "model\x7f"):
        resp = admin_client.put("/api/settings", json={"reranker_model": bad})
        assert resp.status_code == 422, (repr(bad), resp.text)
        assert _settings_kv_row("reranker_model") is None
        assert settings.reranker_model == before

    resp = admin_client.put(
        "/api/settings", json={"reranker_model": "  BAAI/bge-reranker-base  "}
    )
    assert resp.status_code == 200, resp.text
    assert settings.reranker_model == "BAAI/bge-reranker-base"

    for bad in ("", "   ", "a" * 257, "a\x00b"):
        with pytest.raises(ValidationError) as exc:
            Settings(_env_file=None, reranker_model=bad)
        assert ("reranker_model",) in _error_locs(exc.value), repr(bad)


# ── AC9 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("field", MULTIMODAL_LIMIT_FIELDS)
def test_env_rejects_non_positive_multimodal_limits(field):
    for bad in (0, -1):
        with pytest.raises(ValidationError) as exc:
            Settings(_env_file=None, **{field: bad})
        assert (field,) in _error_locs(exc.value), (field, bad)
        assert field in str(exc.value)
    # A positive value still constructs.
    assert getattr(Settings(_env_file=None, **{field: 1}), field) == 1


# ── AC14 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["put", "post"])
def test_readiness_clears_after_embedding_url_fixed(
    admin_client, healthy_app_state, monkeypatch, method
):
    monkeypatch.setattr(settings, "ollama_embedding_url", "")
    healthy_app_state.embedding_config_ok = False

    resp = admin_client.get("/api/healthz")
    assert resp.status_code == 503, resp.text
    assert MISCONFIGURED_ISSUE in resp.json()["issues"]

    resp = getattr(admin_client, method)(
        "/api/settings", json={"ollama_embedding_url": VALID_EMBEDDING_URL}
    )
    assert resp.status_code == 200, resp.text
    assert settings.ollama_embedding_url == VALID_EMBEDDING_URL
    assert app.state.embedding_config_ok is True

    resp = admin_client.get("/api/healthz")
    assert resp.status_code == 200, resp.text
    assert MISCONFIGURED_ISSUE not in json.dumps(resp.json())


@pytest.mark.parametrize(
    "blocked_url", [UNRESOLVABLE_EMBEDDING_URL, OVERLONG_LABEL_EMBEDDING_URL]
)
@pytest.mark.parametrize("method", ["put", "post"])
def test_blocked_embedding_url_save_keeps_startup_degrade(
    admin_client, healthy_app_state, monkeypatch, method, blocked_url
):
    monkeypatch.setattr(settings, "ollama_embedding_url", "")
    healthy_app_state.embedding_config_ok = False

    resp = getattr(admin_client, method)(
        "/api/settings", json={"ollama_embedding_url": blocked_url}
    )
    assert resp.status_code == 422, resp.text
    assert settings.ollama_embedding_url == ""
    assert app.state.embedding_config_ok is False


# ── healthz re-check throttle ────────────────────────────────────────────


def test_healthz_embedding_recheck_is_throttled(healthy_app_state, monkeypatch):
    """While degraded, the unauthenticated healthz probe re-validates the
    embedding URL at most once per TTL (no DNS per probe), and an empty URL
    short-circuits without calling the validator at all."""
    from app.api.routes import health as health_module

    calls: list = []

    def _counting_validate(url):
        calls.append(url)
        raise health_module.URLBlocked("host did not resolve")

    monkeypatch.setattr(
        health_module.EmbeddingService,
        "validate_base_url",
        staticmethod(_counting_validate),
    )
    monkeypatch.setattr(settings, "ollama_embedding_url", UNRESOLVABLE_EMBEDDING_URL)
    healthy_app_state.embedding_config_ok = False
    client = TestClient(app)

    for _ in range(2):
        resp = client.get("/api/healthz")
        assert resp.status_code == 503, resp.text
        assert resp.json()["issues"] == [MISCONFIGURED_ISSUE]
    assert calls == [UNRESOLVABLE_EMBEDDING_URL]

    # After the TTL the check runs again.
    health_module._embedding_recheck_cache["ts"] -= (
        health_module._EMBEDDING_RECHECK_TTL_SECONDS + 1
    )
    resp = client.get("/api/healthz")
    assert resp.status_code == 503, resp.text
    assert len(calls) == 2

    # Empty URL: reported without invoking the validator.
    monkeypatch.setattr(settings, "ollama_embedding_url", "")
    resp = client.get("/api/healthz")
    assert resp.json()["issues"] == [MISCONFIGURED_ISSUE]
    assert len(calls) == 2
