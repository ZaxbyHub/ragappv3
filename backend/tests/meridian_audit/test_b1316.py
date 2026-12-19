"""Acceptance checks for natural-language KMS retrieval (issue #1418).

The SQLite FTS index, KMS store, retrieval service and unified HTTP route
are exercised with the same isolated article fixture.  Metrics printed by AC6
intentionally distinguish the two search surfaces.
"""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.models.database import init_db, run_migrations
from app.services.fts_query import build_fts_match_query
from app.services.kms_retrieval import KMSRetrievalService, build_kms_fts_query
from app.services.kms_store import KMSStore

VAULT = 101
OTHER_VAULT = 102


class _Pool:
    def __init__(self, path):
        self.path = path

    def get_connection(self):
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def release_connection(self, conn):
        conn.close()


@pytest.fixture
def knowledge(tmp_path, monkeypatch):
    path = str(tmp_path / "knowledge.db")
    init_db(path)
    run_migrations(path)
    pool = _Pool(path)
    conn = pool.get_connection()
    conn.execute("INSERT INTO vaults (id, name) VALUES (?, ?)", (VAULT, "North"))
    conn.execute("INSERT INTO vaults (id, name) VALUES (?, ?)", (OTHER_VAULT, "South"))
    conn.commit()
    store = KMSStore(conn)
    article = store.create_entry(
        vault_id=VAULT,
        title="Maple breaks",
        body=(
            "Birch-291 meal vouchers are recorded in the expense register. "
            "Maple break reimbursements are recorded by the finance team."
        ),
        status="published",
    )
    store.create_entry(
        vault_id=VAULT,
        title="Weather observations",
        body="Meal schedules for an unrelated weather observatory.",
        status="published",
    )
    store.create_entry(
        vault_id=OTHER_VAULT,
        title="Foreign meal vouchers",
        body="Meal vouchers recorded in another vault.",
        status="published",
    )
    monkeypatch.setattr(settings, "kms_enabled", True)
    try:
        yield store, KMSRetrievalService(pool), article
    finally:
        conn.close()


@pytest.fixture
def unified(knowledge, monkeypatch):
    from app.api.deps import (
        get_current_user_or_service_account,
        get_db,
        get_evaluate_policy,
    )
    from app.main import app

    store, _, _ = knowledge
    path = store._db.execute("PRAGMA database_list").fetchone()[2]
    pool = _Pool(path)

    def get_test_db():
        conn = pool.get_connection()
        try:
            yield conn
        finally:
            pool.release_connection(conn)

    async def allow(*args):
        return True

    monkeypatch.setitem(app.dependency_overrides, get_db, get_test_db)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user_or_service_account,
        lambda: {"id": 1, "role": "superadmin"},
    )
    monkeypatch.setitem(app.dependency_overrides, get_evaluate_policy, lambda: allow)

    client = TestClient(app)

    def search(query):
        response = client.get(
            "/api/search/unified",
            params={"q": query, "vault_id": VAULT, "types": "kms", "limit": 8},
        )
        assert response.status_code == 200, response.text
        return response.json()["results"]

    try:
        yield search
    finally:
        client.close()


def test_b1316_ac01(knowledge):
    store, _, article = knowledge
    # Stop words must be removed before the eight-content-token limit, while
    # the shared default continues to preserve them for document search.
    query = "what is the and of to in a Birch-291"
    assert build_kms_fts_query(query) == "birch* 291*"
    assert build_fts_match_query("what is x") == "what* is* x*"
    assert build_kms_fts_query("Model-X") == "model* x*"
    model = store.create_entry(
        vault_id=VAULT,
        title="Model-X Runbook",
        body="Hardware guide",
        status="published",
    )
    assert article.id in [row.id for row in store.list_entries(VAULT, search=query)]
    assert model.id in [row.id for row in store.list_entries(VAULT, search="Model-X")]
    assert build_kms_fts_query('NEAR "Maple"') == "near* maple*"


def test_b1316_ac02(knowledge):
    _, service, _ = knowledge
    assert build_kms_fts_query("Who is it?") == ""
    assert service.retrieve("Who is it?", VAULT) == []
    assert service.retrieve("!!! ???", VAULT) == []


def test_b1316_ac03(knowledge):
    store, service, _ = knowledge
    # All valid rows match at least two terms. One-term, archived and foreign
    # rows must not leak into the fallback or displace the eight-row cap.
    for number in range(12):
        store.create_entry(
            vault_id=VAULT,
            title=f"Meridian TLS guide {number}",
            body="Meridian TLS certificate operations.",
            status="published",
        )
    store.create_entry(
        vault_id=VAULT,
        title="Unrelated renewals",
        body="Renew pipelines",
        status="published",
    )
    store.create_entry(
        vault_id=VAULT,
        title="Archived Meridian TLS",
        body="Meridian TLS",
        status="archived",
    )
    store.create_entry(
        vault_id=OTHER_VAULT,
        title="Foreign Meridian TLS",
        body="Meridian TLS",
        status="published",
    )
    query = "Meridian TLS renew"
    assert store.list_entries(VAULT, search=query) == []
    results = service.retrieve(query, VAULT)
    assert len(results) == 8
    assert all(row.title.startswith("Meridian TLS guide") for row in results)
    assert [row.label_placeholder for row in results] == [f"K{i}" for i in range(1, 9)]
    ranked = store._db.execute(
        """
        SELECT e.id FROM kms_entries_fts
        JOIN kms_entries e ON e.id = kms_entries_fts.rowid
        WHERE kms_entries_fts MATCH ? AND e.vault_id = ?
          AND e.status IN ('draft', 'published') AND e.title LIKE 'Meridian TLS guide%'
        ORDER BY rank LIMIT 8
        """,
        ("meridian* OR tls* OR renew*", VAULT),
    ).fetchall()
    assert [row.entry_id for row in results] == [row[0] for row in ranked]


def test_b1316_ac04(knowledge):
    store, service, _ = knowledge
    entry = store.create_entry(
        vault_id=VAULT,
        title="Gateway rotation runbook",
        body="The Meridian TLS certificate rotation interval is 30 days.",
        status="published",
    )

    def ids(query):
        return [row.entry_id for row in service.retrieve(query, VAULT)]

    assert entry.id in ids("What is the Meridian TLS certificate rotation interval?")
    assert entry.id in ids("How often do engineers renew the Meridian TLS certificate?")
    assert ids("Who is it?") == []
    assert entry.id in ids("TLS")
    assert ids("Meridian penguin orchestra") == []


def test_b1316_ac05(knowledge):
    store, service, article = knowledge

    def assert_current():
        for query in ("Where are meal vouchers recorded?", "Birch-291", "Maple breaks"):
            assert article.id in [r.entry_id for r in service.retrieve(query, VAULT)]

    assert_current()
    store.update_entry(article.id, VAULT, status="archived")
    assert article.id not in [
        r.entry_id for r in service.retrieve("meal vouchers", VAULT)
    ]
    store.update_entry(article.id, VAULT, status="published")
    assert_current()


def test_b1316_ac06(knowledge, unified):
    _, service, article = knowledge
    relevant = (
        "Where are meal vouchers recorded?",
        "How can staff find meal vouchers?",
        "Where does finance record meal vouchers?",
    )
    unrelated = ("meal penguin telescope", "weather galaxy nebula")
    literals = ("Birch-291", "Maple breaks")

    def direct(query):
        return [row.entry_id for row in service.retrieve(query, VAULT)]

    def cross_entity(query):
        return [row["id"] for row in unified(query)]

    metrics = {}
    for name, search in (("direct", direct), ("unified", cross_entity)):
        relevant_results = [search(query)[:3] for query in relevant]
        ranks = [
            (row.index(article.id) + 1) if article.id in row else None
            for row in relevant_results
        ]
        unrelated_results = [search(query)[:3] for query in unrelated]
        literal_results = [search(query)[:3] for query in literals]
        metrics[name] = {
            "recall_at_3": sum(rank is not None for rank in ranks) / len(ranks),
            "first_relevant_rank": ranks,
            "false_positives": sum(len(row) for row in unrelated_results),
            "literal_regressions": sum(
                article.id not in row for row in literal_results
            ),
        }

    print(f"KMS search evaluation: {metrics}")
    assert metrics["direct"]["recall_at_3"] == 1.0
    assert metrics["direct"]["false_positives"] == 0
    assert metrics["unified"]["false_positives"] == 0
    assert metrics["direct"]["literal_regressions"] == 0
    assert metrics["unified"]["literal_regressions"] == 0
