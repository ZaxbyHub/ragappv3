"""Issue #1516: dense search refines IvfPq candidates against full vectors.

AC1/AC2 run against a REAL fully-indexed LanceDB store with grouped
vectors (real neighbours, not random noise). The recording-table tests
pin the query-builder wiring on both dense paths and the bypass
control — they fail if the refine call is removed. AC5 (real-vault
threshold replay) is non-executable without an embedding model and is
not claimed here.
"""

from __future__ import annotations

import random
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.services.vector_store import VectorStore


def _grouped_vectors(rng: random.Random, dim: int = 128, groups: int = 16, per_group: int = 64):
    centroids = [
        [rng.gauss(0.0, 1.0) for _ in range(dim)] for _ in range(groups)
    ]
    rows = []
    for group, centroid in enumerate(centroids):
        for member in range(per_group):
            # Loose clusters (sigma 0.35): tight clusters make PQ
            # approximation look free, so the tests would pass even
            # without refinement.
            vector = [c + rng.gauss(0.0, 0.35) for c in centroid]
            rows.append(
                {
                    "id": f"chunk-{group}-{member}",
                    "text": f"group {group} member {member}",
                    "file_id": f"file-{group}",
                    "vault_id": "0",
                    "chunk_index": member,
                    "chunk_scale": "default",
                    "sparse_embedding": "{}",
                    "metadata": "{}",
                    "embedding": vector,
                }
            )
    return centroids, rows


async def _seeded_store(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "embedding_dim", 128)
    rng = random.Random(1516)
    centroids, rows = _grouped_vectors(rng)
    store = VectorStore(db_path=tmp_path / "lance")
    await store.connect()
    await store.init_table(128)
    await store.add_chunks(rows)
    # A search triggers index creation; then the store must be fully
    # indexed before any overlap claim means anything.
    await store.search(centroids[0], limit=1, hybrid=False)
    indices = await store.table.list_indices()
    assert any(
        getattr(idx, "index_type", None) == "IvfPq" for idx in indices
    ), f"no IvfPq index built: {indices}"
    assert await store._vector_index_needs_creation() is False
    for idx in indices:
        if getattr(idx, "index_type", None) != "IvfPq":
            continue
        # Hard precondition: a missing attribute must fail, not skip —
        # the fully-indexed claim is meaningless without row-level proof.
        assert getattr(idx, "num_unindexed_rows", None) == 0, (
            f"IvfPq index has {getattr(idx, 'num_unindexed_rows', None)!r} "
            "unindexed rows (expected 0)"
        )
    return store, centroids, rows


def _query_vectors(rng: random.Random, centroids, count: int = 40):
    queries = []
    for i in range(count):
        centroid = centroids[i % len(centroids)]
        queries.append([c + rng.gauss(0.0, 0.35) for c in centroid])
    return queries


@pytest.mark.asyncio
async def test_top20_matches_exact_search(tmp_path, monkeypatch):
    store, centroids, _rows = await _seeded_store(tmp_path, monkeypatch)
    rng = random.Random(1517)
    overlaps = []
    for query in _query_vectors(rng, centroids):
        exact = await store.search(
            query, limit=20, hybrid=False, bypass_vector_index=True
        )
        refined = await store.search(query, limit=20, hybrid=False)
        exact_ids = {r["id"] for r in exact}
        refined_ids = {r["id"] for r in refined}
        overlaps.append(len(exact_ids & refined_ids) / 20.0)
    mean_overlap = sum(overlaps) / len(overlaps)
    assert mean_overlap >= 0.90, (
        f"mean top-20 overlap with exact search is {mean_overlap:.3f} "
        f"(< 0.90); per-query: {[round(o, 2) for o in overlaps]}"
    )


@pytest.mark.asyncio
async def test_distances_are_true(tmp_path, monkeypatch):
    store, centroids, _rows = await _seeded_store(tmp_path, monkeypatch)
    rng = random.Random(1518)
    worst = 0.0
    for query in _query_vectors(rng, centroids):
        exact = await store.search(
            query, limit=20, hybrid=False, bypass_vector_index=True
        )
        refined = await store.search(query, limit=20, hybrid=False)
        exact_distances = {r["id"]: r["_distance"] for r in exact}
        for result in refined:
            if result["id"] in exact_distances:
                worst = max(worst, abs(result["_distance"] - exact_distances[result["id"]]))
    assert worst <= 0.001, f"refined distance deviates from exact by {worst}"


class RecordingQuery:
    def __init__(self, table):
        self._table = table

    def distance_type(self, metric):
        self._table.events.append(("distance_type", metric))
        return self

    def bypass_vector_index(self):
        self._table.events.append(("bypass_vector_index",))
        return self

    def refine_factor(self, factor):
        self._table.events.append(("refine_factor", factor))
        return self

    def where(self, expr):
        self._table.events.append(("where", expr))
        return self

    def limit(self, n):
        self._table.events.append(("limit", n))
        return self

    async def to_list(self):
        self._table.events.append(("to_list",))
        return [{"id": "1_0", "file_id": "1", "text": "x", "_distance": 0.1}]


class RecordingTable:
    def __init__(self):
        self.events = []

    async def search(self, embedding, query_type="vector"):
        self.events.append(("search", query_type))
        if query_type != "vector":
            raise RuntimeError("FTS not used in this test")
        return RecordingQuery(self)

    async def count_rows(self, filter=None):
        return 5

    async def list_indices(self):
        return []


def _make_store():
    store = VectorStore()
    store.db = object()
    store.table = RecordingTable()
    return store


@pytest.mark.asyncio
async def test_unscaled_fallback_refines(monkeypatch):
    """The unscaled dense path (multi-scale disabled) refines too."""
    monkeypatch.setattr(settings, "multi_scale_indexing_enabled", False)
    store = _make_store()
    results = await store.search([0.1] * 128, limit=5, hybrid=False)
    assert results
    refine_calls = [e for e in store.table.events if e[0] == "refine_factor"]
    assert refine_calls, f"refine_factor never called: {store.table.events}"
    assert all(e[1] == settings.vector_refine_factor for e in refine_calls)
    assert not any(e[0] == "bypass_vector_index" for e in store.table.events)


@pytest.mark.asyncio
async def test_unscaled_bypass_unchanged(monkeypatch):
    """The unscaled dense path (multi-scale disabled) also preserves
    bypass: bypass_vector_index is taken and refine_factor is not."""
    monkeypatch.setattr(settings, "multi_scale_indexing_enabled", False)
    store = _make_store()
    results = await store.search(
        [0.1] * 128, limit=5, hybrid=False, bypass_vector_index=True
    )
    assert results
    assert any(e[0] == "bypass_vector_index" for e in store.table.events)
    assert not any(e[0] == "refine_factor" for e in store.table.events), (
        f"bypass search must not refine: {store.table.events}"
    )


@pytest.mark.asyncio
async def test_multi_scale_search_refines(monkeypatch):
    monkeypatch.setattr(settings, "multi_scale_indexing_enabled", True)
    monkeypatch.setattr(settings, "multi_scale_chunk_sizes", "512,1024")
    store = _make_store()
    results = await store.search([0.1] * 128, limit=5, hybrid=False)
    assert results
    refine_calls = [e for e in store.table.events if e[0] == "refine_factor"]
    assert refine_calls, f"refine_factor never called: {store.table.events}"
    assert all(e[1] == settings.vector_refine_factor for e in refine_calls)
    assert not any(e[0] == "bypass_vector_index" for e in store.table.events)


def test_vector_refine_factor_range():
    """vector_refine_factor must be within 1..64, like its siblings."""
    with patch.dict("os.environ", {"VECTOR_REFINE_FACTOR": "0"}):
        with pytest.raises(ValidationError, match="vector_refine_factor must be >= 1"):
            Settings()
    with patch.dict("os.environ", {"VECTOR_REFINE_FACTOR": "-1"}):
        with pytest.raises(ValidationError, match="vector_refine_factor must be >= 1"):
            Settings()
    with patch.dict("os.environ", {"VECTOR_REFINE_FACTOR": "65"}):
        with pytest.raises(ValidationError, match="vector_refine_factor must be <= 64"):
            Settings()
    with patch.dict("os.environ", {"VECTOR_REFINE_FACTOR": "5"}):
        assert Settings().vector_refine_factor == 5


@pytest.mark.asyncio
async def test_bypass_unchanged():
    store = _make_store()
    results = await store.search(
        [0.1] * 128, limit=5, hybrid=False, bypass_vector_index=True
    )
    assert results
    assert any(e[0] == "bypass_vector_index" for e in store.table.events)
    assert not any(e[0] == "refine_factor" for e in store.table.events), (
        f"bypass search must not refine: {store.table.events}"
    )
