"""Regression coverage for legacy Wiki entity alias shapes."""

import json
import sqlite3
from unittest.mock import MagicMock

import pytest

from app.models.database import run_migrations
from app.services.wiki_linter import WikiLinter
from app.services.wiki_retrieval import WikiRetrievalService
from app.services.wiki_store import WikiStore


@pytest.fixture
def wiki(tmp_path):
    db_path = str(tmp_path / "wiki.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("INSERT OR IGNORE INTO vaults (id, name) VALUES (1, 'Test')")
    conn.commit()
    yield conn, WikiStore(conn)
    conn.close()


def _set_aliases(conn, entity_id, value):
    conn.execute(
        "UPDATE wiki_entities SET aliases_json = ? WHERE id = ?",
        (json.dumps(value), entity_id),
    )
    conn.commit()


@pytest.mark.parametrize("legacy", [None, 5, "ALPHA", [1], ["kept", 1, None]])
def test_linter_tolerates_non_array_aliases(wiki, legacy):
    conn, store = wiki
    store.upsert_entity(vault_id=1, canonical_name="First", aliases=["Shared", "A", "kept"])
    store.upsert_entity(vault_id=1, canonical_name="Second", aliases=["Shared"])
    bad = store.upsert_entity(vault_id=1, canonical_name="Legacy")
    _set_aliases(conn, bad.id, legacy)

    findings = WikiLinter(conn, store).run_lint(1)
    duplicates = [f.title for f in findings if f.finding_type == "duplicate_entity"]
    assert duplicates == ["Duplicate alias: 'shared'"]


@pytest.mark.parametrize("legacy", [None, 5, "ALPHA", [1], ["kept", 1, None]])
def test_upsert_tolerates_non_array_aliases(wiki, legacy):
    conn, store = wiki
    entity = store.upsert_entity(vault_id=1, canonical_name="Legacy")
    _set_aliases(conn, entity.id, legacy)

    updated = store.upsert_entity(vault_id=1, canonical_name="Legacy", aliases=["New alias"])
    stored = conn.execute(
        "SELECT aliases_json FROM wiki_entities WHERE id = ?", (entity.id,)
    ).fetchone()[0]
    assert updated.aliases == ["New alias"]
    assert json.loads(stored) == ["New alias"]


@pytest.mark.parametrize("legacy", [None, 5])
def test_retrieve_tolerates_non_array_aliases(wiki, legacy):
    conn, store = wiki
    bad = store.upsert_entity(vault_id=1, canonical_name="ALPHA")
    _set_aliases(conn, bad.id, legacy)
    page = store.create_page(vault_id=1, title="Good page", page_type="entity")
    store.update_page(page.id, vault_id=1, status="verified")
    store.upsert_entity(vault_id=1, canonical_name="Good entity", aliases=["ALPHA"], page_id=page.id)
    pool = MagicMock()
    pool.get_connection.return_value = conn

    results = WikiRetrievalService(pool=pool).retrieve("ALPHA", vault_id=1)
    assert any(r.page_id == page.id and r.score_type == "exact_entity" for r in results)


@pytest.mark.parametrize("legacy", ["ALPHA", {"name": "ALPHA"}, ["ALPHA", 1]])
def test_retrieve_ignores_wrong_shape_alias_matches(wiki, legacy):
    conn, store = wiki
    page = store.create_page(vault_id=1, title="Legacy page", page_type="entity")
    store.update_page(page.id, vault_id=1, status="verified")
    entity = store.upsert_entity(vault_id=1, canonical_name="LEGACY", page_id=page.id)
    _set_aliases(conn, entity.id, legacy)
    pool = MagicMock()
    pool.get_connection.return_value = conn
    service = WikiRetrievalService(pool=pool)

    canonical = service.retrieve("LEGACY", vault_id=1)
    assert any(r.page_id == page.id and r.score_type == "exact_entity" for r in canonical)
    alias = service.retrieve("ALPHA", vault_id=1)
    assert not any(r.page_id == page.id and r.score_type == "exact_entity" for r in alias)
