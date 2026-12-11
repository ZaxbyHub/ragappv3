"""Frozen public-search contracts for multi-scale retrieval (issue #1314)."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vector_store import VectorStore

_EMBEDDING_DIM = 384


def _mock_store(tmp_path: Path, default_rows: bool) -> VectorStore:
    store = VectorStore(db_path=tmp_path / "vectors")
    store.table = MagicMock()
    store.table.list_indices = AsyncMock(return_value=[])
    store.table.count_rows = AsyncMock(return_value=0)
    metadata_query = MagicMock()
    metadata_query.where.return_value = metadata_query
    metadata_query.select.return_value = metadata_query
    metadata_query.limit.return_value = metadata_query
    metadata_query.to_list = AsyncMock(
        return_value=[{"id": "default-row"}] if default_rows else []
    )
    store.table.query.return_value = metadata_query
    store._embedding_dim = _EMBEDDING_DIM
    store._search_semaphore = asyncio.Semaphore(4)
    store._vector_index_needs_creation = AsyncMock(return_value=False)
    return store


def _search_settings(scales: str, rrf_k: int = 60):
    settings_patch = patch("app.services.vector_store.settings")
    settings = settings_patch.start()
    settings.multi_scale_indexing_enabled = True
    settings.multi_scale_chunk_sizes = scales
    settings.multi_scale_rrf_k = rrf_k
    settings.search_semaphore_timeout_seconds = 30.0
    return settings_patch, settings


def _span_record(
    file_id: str,
    scale: str,
    original_text: str,
    start: int,
    end: int,
    chunk_index: int,
    generation_hash: str = "abc12345",
) -> dict:
    """Represent a chunk using production text metadata and generation IDs."""
    raw_text = original_text[start:end]
    return {
        "id": f"{file_id}_{generation_hash}_{scale}_{chunk_index}",
        "file_id": file_id,
        "vault_id": "vault-1",
        "text": raw_text,
        "chunk_index": chunk_index,
        "chunk_scale": scale,
        "metadata": json.dumps({"raw_text": raw_text}),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("default_rows", [True, False])
async def test_public_search_adds_default_scale_only_when_present_and_vault_scoped(
    tmp_path: Path,
    default_rows: bool,
) -> None:
    store = _mock_store(tmp_path, default_rows)
    calls = []

    async def search_scale(
        embedding,
        scale,
        fetch_k,
        filter_expr=None,
        vault_id=None,
        **kwargs,
    ):
        calls.append((scale, filter_expr, vault_id))
        return []

    store._search_single_scale = search_scale
    settings_patch, _ = _search_settings("768,1536")
    try:
        await store.search(
            embedding=[0.0] * _EMBEDDING_DIM,
            limit=5,
            filter_expr="file_id != 'excluded'",
            vault_id="vault-1",
        )
    finally:
        settings_patch.stop()

    searched_scales = {scale for scale, _, _ in calls}
    assert searched_scales == (
        {"768", "1536", "default"} if default_rows else {"768", "1536"}
    )
    assert all(
        filter_expr == "file_id != 'excluded'" and vault_id == "vault-1"
        for _, filter_expr, vault_id in calls
    )

    probe_call = store.table.query.return_value.where.call_args
    assert probe_call is not None
    probe_filter = str(probe_call.args[0])
    assert "chunk_scale = 'default'" in probe_filter
    assert "vault_id = 'vault-1'" in probe_filter
    assert "file_id != 'excluded'" in probe_filter


@pytest.mark.asyncio
async def test_public_search_fuses_overlapping_source_spans_without_cross_file_or_span_merges(
    tmp_path: Path,
) -> None:
    store = _mock_store(tmp_path, default_rows=False)
    source_a = " ".join(f"alpha sentence {index}" for index in range(100))
    source_b = " ".join(f"bravo sentence {index}" for index in range(100))
    source_d = " ".join(f"delta sentence {index}" for index in range(160))
    source_e = " ".join(f"echo{index:03d}" for index in range(40))
    lists = {}

    for scale in ("768", "1536"):
        placements = {
            0: _span_record("file-a", scale, source_a, 0, 100, 0),
            5: _span_record("file-b", scale, source_b, 0, 100, 5),
            7: _span_record("file-c", scale, source_a, 0, 100, 7),
            10: _span_record("file-a", scale, source_a, 500, 600, 10),
        }
        if scale == "1536":
            placements[0] = _span_record("other-top", scale, source_b, 200, 300, 0)
            placements[19] = _span_record("file-a", scale, source_a, 5, 105, 19)
            placements[14] = _span_record("file-d", scale, source_d, 1000, 1200, 14)
            placements[15] = _span_record("file-e", scale, source_e, 0, 160, 15)
            placements[16] = _span_record(
                "file-generation",
                scale,
                source_a,
                300,
                400,
                16,
                generation_hash="bbbbbbbb",
            )
        else:
            placements[12] = _span_record("file-d", scale, source_d, 1000, 1120, 12)
            placements[13] = _span_record("file-d", scale, source_d, 1120, 1200, 13)
            placements[14] = _span_record("file-e", scale, source_e, 0, 80, 14)
            placements[15] = _span_record("file-e", scale, source_e, 80, 160, 15)
            placements[16] = _span_record(
                "file-generation",
                scale,
                source_a,
                300,
                400,
                16,
                generation_hash="aaaaaaaa",
            )

        result_list = []
        for rank in range(20):
            result_list.append(
                placements.get(
                    rank,
                    _span_record(
                        f"filler-{scale}-{rank}",
                        scale,
                        f"unique filler {scale} rank {rank} evidence record",
                        0,
                        len(f"unique filler {scale} rank {rank} evidence record"),
                        rank,
                    ),
                )
            )
        lists[scale] = result_list

    async def search_scale(embedding, scale, fetch_k, **kwargs):
        return lists[scale]

    store._search_single_scale = search_scale

    async def search_with_k(rrf_k: int):
        settings_patch, _ = _search_settings("768,1536", rrf_k)
        try:
            return await store.search(
                embedding=[0.0] * _EMBEDDING_DIM,
                limit=100,
            )
        finally:
            settings_patch.stop()

    small_k_results = await search_with_k(1)
    large_k_results = await search_with_k(60)

    def raw_text(row: dict) -> str:
        return json.loads(row["metadata"])["raw_text"]

    def span_rows(results, file_id: str, source_text: str) -> list[dict]:
        return [
            row
            for row in results
            if row["file_id"] == file_id
            and raw_text(row) == source_text
        ]

    overlapping_rows = [
        row
        for row in large_k_results
        if row["file_id"] == "file-a"
        and raw_text(row) in {source_a[0:100], source_a[5:105]}
    ]
    assert len(overlapping_rows) == 1
    assert overlapping_rows[0]["_rrf_score"] == pytest.approx(1 / 61 + 1 / 80)
    assert len(span_rows(large_k_results, "file-a", source_a[500:600])) == 1
    assert len(span_rows(large_k_results, "file-c", source_a[0:100])) == 1

    stronger_overlap = span_rows(large_k_results, "file-d", source_d[1000:1120])
    weaker_overlap = span_rows(large_k_results, "file-d", source_d[1120:1200])
    assert len(stronger_overlap) == 1
    assert len(weaker_overlap) == 1
    assert stronger_overlap[0]["_rrf_score"] == pytest.approx(1 / 73 + 1 / 75)
    assert weaker_overlap[0]["_rrf_score"] == pytest.approx(1 / 74)

    tied_overlap_rows = [
        row
        for row in large_k_results
        if row["file_id"] == "file-e"
        and raw_text(row) in {source_e[0:80], source_e[80:160], source_e[0:160]}
    ]
    assert len(tied_overlap_rows) == 3
    assert len(
        {
            (row["file_id"], raw_text(row))
            for row in tied_overlap_rows
        }
    ) == 3

    generation_rows = [
        row for row in large_k_results if row["file_id"] == "file-generation"
    ]
    assert len(generation_rows) == 2
    assert {
        row["id"].split("_")[1] for row in generation_rows
    } == {"aaaaaaaa", "bbbbbbbb"}

    small_k_top = small_k_results[0]
    large_k_top = large_k_results[0]
    assert small_k_top["file_id"] == "file-a"
    assert raw_text(small_k_top) in {source_a[0:100], source_a[5:105]}
    assert large_k_top["file_id"] == "file-b"


@pytest.mark.asyncio
async def test_public_search_single_configured_scale_also_searches_default_only(
    tmp_path: Path,
) -> None:
    store = _mock_store(tmp_path, default_rows=True)
    calls = []
    # At the pre-fix baseline, a single scale fell through to this dense query.
    dense_query = MagicMock()
    dense_query.distance_type.return_value = dense_query
    dense_query.where.return_value = dense_query
    dense_query.limit.return_value = dense_query
    dense_query.to_list = AsyncMock(return_value=[{"chunk_scale": "1536"}])
    store.table.search = AsyncMock(return_value=dense_query)

    async def search_scale(embedding, scale, fetch_k, **kwargs):
        calls.append(scale)
        return []

    store._search_single_scale = search_scale
    settings_patch, _ = _search_settings("768")
    try:
        await store.search(
            embedding=[0.0] * _EMBEDDING_DIM,
            limit=5,
            vault_id="vault-1",
        )
    finally:
        settings_patch.stop()

    assert set(calls) == {"768", "default"}
    assert "1536" not in calls

