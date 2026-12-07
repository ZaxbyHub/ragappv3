"""PR #1293 R-002: ``get_connection_async`` keeps the caller's contextvars.

The async checkout runs ``get_connection`` on the pool's dedicated executor.
``ThreadPoolExecutor.submit`` does not copy contextvars, so without an
explicit ``copy_context().run`` the ``pool_exhausted`` warning emitted on the
worker carried an empty ``request_id`` -- the one log line that most needs
request correlation. Since #1220 every request-scoped ``get_db`` checkout
goes through this path.
"""

from __future__ import annotations

import logging

import pytest

from app.models import database as app_database
from app.models.database import SQLiteConnectionPool
from app.utils.request_context import RequestIdFilter, request_id_var


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self.addFilter(RequestIdFilter())

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def capture():
    handler = _Capture()
    db_logger = logging.getLogger(app_database.__name__)
    db_logger.addHandler(handler)
    try:
        yield handler
    finally:
        db_logger.removeHandler(handler)


async def test_pool_exhausted_log_carries_request_id(tmp_path, monkeypatch, capture):
    monkeypatch.setattr(app_database, "CHECKOUT_WAIT_SECONDS", 0.05)
    pool = SQLiteConnectionPool(str(tmp_path / "ctx.db"), max_size=1)
    held = pool.get_connection()
    token = request_id_var.set("req-1293")
    try:
        with pytest.raises(RuntimeError, match="Could not obtain a connection"):
            await pool.get_connection_async()
    finally:
        request_id_var.reset(token)
        pool.release_connection(held)
        pool.close_all()

    exhausted = [r for r in capture.records if r.getMessage().startswith("pool_exhausted")]
    assert exhausted, "no pool_exhausted event was logged"
    assert [r.request_id for r in exhausted] == ["req-1293"] * len(exhausted)

