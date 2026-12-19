"""Focused real-SQLite regressions for KMS search feedback on PR #1424."""

import json
import sqlite3

import pytest

from app.config import settings
from app.models.database import init_db, run_migrations
from app.services.kms_retrieval import KMSRetrievalService
from app.services.kms_store import KMSStore

VAULT_ID = 7424


class _Pool:
    def __init__(self, path: str) -> None:
        self.path = path

    def get_connection(self):
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def release_connection(self, conn) -> None:
        conn.close()


@pytest.fixture
def kms_search(tmp_path, monkeypatch):
    db_path = str(tmp_path / "kms-feedback.db")
    init_db(db_path)
    run_migrations(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("INSERT INTO vaults (id, name) VALUES (?, ?)", (VAULT_ID, "Feedback"))
    conn.commit()
    store = KMSStore(conn)
    service = KMSRetrievalService(_Pool(db_path))
    monkeypatch.setattr(settings, "kms_enabled", True)
    try:
        yield conn, store, service
    finally:
        conn.close()


def _insert_entry(conn, *, title, body, status="published", tags=()):
    cur = conn.execute(
        """INSERT INTO kms_entries
           (vault_id, slug, title, body, summary, tags_json, source_type, status)
           VALUES (?, ?, ?, ?, '', ?, 'manual', ?)""",
        (
            VAULT_ID,
            title.lower().replace(" ", "-"),
            title,
            body,
            json.dumps(list(tags)),
            status,
        ),
    )
    return cur.lastrowid


@pytest.mark.parametrize(
    "query",
    ("How should I bake sourdough bread", "How do I reset my password"),
)
def test_quorum_ignores_reported_filler_pairs(kms_search, query):
    conn, _, service = kms_search
    _insert_entry(
        conn,
        title="Weather desk",
        body="Forecasts should be sunny. Issue daily.",
    )
    _insert_entry(
        conn,
        title="Router reset guide",
        body="Issue: reset the router after a power interruption.",
    )
    conn.commit()

    assert service.retrieve(query, VAULT_ID) == []


def test_quorum_rejects_only_single_letter_prefixes_but_store_keeps_model_x(kms_search):
    conn, store, service = kms_search
    _insert_entry(conn, title="Letter lookalikes", body="Xylophone yellow.")
    model_id = _insert_entry(
        conn,
        title="Model-X Runbook",
        body="Hardware service instructions.",
    )
    conn.commit()

    assert service.retrieve("x y z", VAULT_ID) == []
    assert [row.id for row in store.list_entries(VAULT_ID, search="Model-X")] == [
        model_id
    ]


def test_quorum_still_returns_a_two_content_term_match(kms_search):
    conn, _, service = kms_search
    _insert_entry(
        conn,
        title="Meridian TLS guide",
        body="Certificate operations and rotation instructions.",
    )
    conn.commit()

    results = service.retrieve("Meridian TLS renew", VAULT_ID)
    assert [row.title for row in results] == ["Meridian TLS guide"]


def test_status_and_tag_filters_reach_entries_beyond_candidate_cap(kms_search):
    conn, store, _ = kms_search
    # More than the 500-row FTS candidate cap, all ranked ahead of the filtered
    # targets because the query terms are in each decoy title, not a long body.
    conn.executemany(
        """INSERT INTO kms_entries
           (vault_id, slug, title, body, summary, tags_json, source_type, status)
           VALUES (?, ?, ?, '', '', '[]', 'manual', 'draft')""",
        [(VAULT_ID, f"decoy-{n}", f"Quartz silver decoy {n}") for n in range(520)],
    )
    # Ranking must also ignore malformed metadata on unrelated candidates.
    conn.execute("UPDATE kms_entries SET tags_json = 'x' WHERE slug = 'decoy-519'")
    conn.commit()
    status_id = _insert_entry(
        conn,
        title="Status target",
        body=("Quartz silver " + "filler " * 3000),
        status="published",
    )
    tag_id = _insert_entry(
        conn,
        title="Tag target",
        body=("Quartz silver " + "filler " * 3000),
        status="draft",
        tags=("priority",),
    )
    # The post-filter accepts matching values in legacy objects and strings.
    # Put both shapes beyond the same candidate cap as the array-tag target.
    object_tag_id = _insert_entry(
        conn,
        title="Object tag target",
        body=("Quartz silver " + "filler " * 3000),
        status="draft",
    )
    scalar_tag_id = _insert_entry(
        conn,
        title="Scalar tag target",
        body=("Quartz silver " + "filler " * 3000),
        status="draft",
    )
    conn.executemany(
        "UPDATE kms_entries SET tags_json = ? WHERE id = ?",
        (
            (json.dumps({"scope": "priority"}), object_tag_id),
            (json.dumps("priority"), scalar_tag_id),
        ),
    )

    combined_id = _insert_entry(
        conn,
        title="Combined target",
        body=("Quartz silver " + "filler " * 3000),
        status="published",
        tags=("priority",),
    )

    matching_tags = {tag_id, object_tag_id, scalar_tag_id, combined_id}
    for status, tag, expected in (
        ("published", None, {status_id, combined_id}),
        (None, "priority", matching_tags),
        ("published", "priority", {combined_id}),
    ):
        rows = store.list_entries(
            VAULT_ID, status=status, tag=tag, search="quartz silver", per_page=10
        )
        assert {row.id for row in rows} == expected
        assert store.count_entries(
            VAULT_ID, status=status, tag=tag, search="quartz silver"
        ) == len(expected)
    # Restore the malformed decoy before checking the unguarded no-search
    # path. The FTS assertions above already exercised the malformed guard.
    conn.execute("UPDATE kms_entries SET tags_json = '[]' WHERE slug = 'decoy-519'")
    rows = store.list_entries(VAULT_ID, tag="priority", per_page=10)
    assert {row.id for row in rows} == matching_tags
    assert store.count_entries(VAULT_ID, tag="priority") == len(matching_tags)
