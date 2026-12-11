"""Regression contracts for PR #1325 multi-scale review findings."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vector_store import VectorStore
from app.utils.fusion import cross_scale_span_ids, rrf_fuse


def _span(record_id: str, scale: str, raw_text: str, metadata=None) -> dict:
    return {
        "id": record_id,
        "vault_id": "vault-1",
        "file_id": "file-1",
        "chunk_scale": scale,
        "metadata": {"raw_text": raw_text} if metadata is None else metadata,
    }


def _words(count: int) -> list[str]:
    return [f"distinctive{index:02d}" for index in range(count)]


def _record(scale: str, index: int, words: list[str]) -> dict:
    return _span(
        f"file-1_aaaaaaaa_{scale}_{index}",
        scale,
        " ".join(words),
    )


@pytest.mark.parametrize(
    ("first_distance", "second_distance", "expected_id"),
    [
        (0.8, 0.2, "second"),
        (0.2, 0.2, "first"),
        (None, 0.2, "second"),
        (float("nan"), float("inf"), "first"),
    ],
)
def test_rrf_alias_keeps_lowest_finite_distance_record(
    first_distance, second_distance, expected_id
):
    first = {"id": "first", "_distance": first_distance}
    second = {"id": "second", "_distance": second_distance}

    result = rrf_fuse(
        [[first], [second]],
        canonical_ids={"first": "shared-span", "second": "shared-span"},
    )

    assert len(result) == 1
    assert result[0]["id"] == expected_id
    assert result[0]["_rrf_score"] == pytest.approx(2 / 61)


def test_rrf_without_canonical_alias_keeps_existing_record_selection():
    first = {"id": "same-id", "_distance": 0.8}
    second = {"id": "same-id", "_distance": 0.2}

    result = rrf_fuse([[first], [second]])

    assert len(result) == 1
    assert result[0]["_distance"] == 0.8


@pytest.mark.parametrize(
    ("short_count", "long_count", "common_count", "expected_alias"),
    [
        (6, 9, 6, False),  # only two shingles: below the three-shingle floor
        (7, 10, 7, True),  # exactly three shingles
        (8, 10, 7, True),  # three of four: exactly 75% containment
        (9, 10, 7, False),  # three of five: below 75% containment
    ],
)
def test_span_alias_threshold_boundaries(
    short_count, long_count, common_count, expected_alias
):
    short_words = _words(short_count)
    long_words = short_words[:common_count] + [
        f"extra{index:02d}" for index in range(long_count - common_count)
    ]
    aliases = cross_scale_span_ids(
        [
            [_record("768", 0, short_words)],
            [_record("1536", 0, long_words)],
        ]
    )

    expected = (
        {"file-1_aaaaaaaa_1536_0": "file-1_aaaaaaaa_768_0"}
        if expected_alias
        else {}
    )
    assert aliases == expected


@pytest.mark.parametrize(
    ("second_id", "second_scale", "second_metadata"),
    [
        ("file-1_legacy_1536_0", "1536", None),
        ("file-1_aaaaaaaa_1536_0", "1536", "{malformed"),
        ("file-1_aaaaaaaa_1536_0", "1536", {"text": "enriched text only"}),
    ],
)
def test_legacy_or_malformed_records_do_not_create_span_alias(
    second_id, second_scale, second_metadata
):
    raw_text = " ".join(_words(8))
    first = _record("768", 0, _words(8))
    second = _span(
        second_id,
        second_scale,
        raw_text,
        metadata=second_metadata,
    )

    assert cross_scale_span_ids([[first], [second]]) == {}


def test_overlong_original_text_and_metadata_do_not_create_span_alias():
    raw_text = " ".join(_words(8))
    first = _span("file-1_aaaaaaaa_768_0", "768", raw_text)
    long_text = _span("file-1_aaaaaaaa_1536_0", "1536", raw_text + " extra" * 1400)
    long_metadata = _span(
        "file-1_aaaaaaaa_1536_0", "1536", raw_text,
        metadata=json.dumps({"raw_text": raw_text, "other": "x" * 66_000}),
    )
    assert cross_scale_span_ids([[first], [long_text]]) == {}
    assert cross_scale_span_ids([[first], [long_metadata]]) == {}


@pytest.mark.asyncio
async def test_default_scale_probe_failure_still_searches_default_scale(tmp_path: Path):
    store = VectorStore(db_path=tmp_path / "probe-failure")
    store.db = object()
    store.table = MagicMock()
    store._embedding_dim = 384
    store._search_semaphore = asyncio.Semaphore(4)
    store._vector_index_needs_creation = AsyncMock(return_value=False)

    probe = MagicMock()
    probe.where.return_value = probe
    probe.select.return_value = probe
    probe.limit.return_value = probe
    probe.to_list = AsyncMock(side_effect=RuntimeError("probe unavailable"))
    store.table.query.return_value = probe

    calls = []

    async def search_scale(embedding, scale, fetch_k, **kwargs):
        calls.append((scale, kwargs.get("filter_expr"), kwargs.get("vault_id")))
        return [{"id": f"result-{scale}"}] if scale == "default" else []

    store._search_single_scale = search_scale
    with patch("app.services.vector_store.settings") as settings:
        settings.multi_scale_indexing_enabled = True
        settings.multi_scale_chunk_sizes = "768"
        settings.multi_scale_rrf_k = 60
        settings.search_semaphore_timeout_seconds = 30.0
        results = await store.search(
            embedding=[0.0] * 384,
            limit=5,
            filter_expr="kind = 'note'",
            vault_id="vault-1",
            hybrid=False,
        )

    assert {call[0] for call in calls} == {"768", "default"}
    assert all(call[1:] == ("kind = 'note'", "vault-1") for call in calls)
    assert results[0]["id"] == "result-default"


@pytest.mark.asyncio
async def test_span_matcher_dispatches_off_the_event_loop(tmp_path: Path, monkeypatch):
    import threading

    import app.services.vector_store as vector_store_module

    store = VectorStore(db_path=tmp_path / "off-loop-matcher")
    store.db = object()
    store.table = MagicMock()
    store._embedding_dim = 384
    store._search_semaphore = asyncio.Semaphore(4)
    store._vector_index_needs_creation = AsyncMock(return_value=False)
    probe = MagicMock()
    probe.where.return_value = probe
    probe.select.return_value = probe
    probe.limit.return_value = probe
    probe.to_list = AsyncMock(return_value=[{"id": "default-row"}])
    store.table.query.return_value = probe

    async def search_scale(embedding, scale, fetch_k, **kwargs):
        return [{"id": f"result-{scale}"}]

    store._search_single_scale = search_scale
    matcher_threads = []

    def matcher(_result_lists):
        matcher_threads.append(threading.get_ident())
        return {}

    monkeypatch.setattr(vector_store_module, "cross_scale_span_ids", matcher)
    event_loop_thread = threading.get_ident()
    with patch("app.services.vector_store.settings") as settings:
        settings.multi_scale_indexing_enabled = True
        settings.multi_scale_chunk_sizes = "768"
        settings.multi_scale_rrf_k = 60
        settings.search_semaphore_timeout_seconds = 30.0
        await store.search(embedding=[0.0] * 384, limit=5, hybrid=False)

    assert len(matcher_threads) == 1
    assert matcher_threads[0] != event_loop_thread


@pytest.mark.asyncio
async def test_cancelled_search_keeps_slot_until_matcher_worker_finishes(
    tmp_path: Path, monkeypatch
):
    import threading

    import app.services.vector_store as vector_store_module

    store = VectorStore(db_path=tmp_path / "cancelled-matcher")
    store.db = object()
    store.table = MagicMock()
    store._embedding_dim = 384
    store._search_semaphore = asyncio.Semaphore(1)
    store._vector_index_needs_creation = AsyncMock(return_value=False)
    probe = MagicMock()
    probe.where.return_value = probe
    probe.select.return_value = probe
    probe.limit.return_value = probe
    probe.to_list = AsyncMock(return_value=[{"id": "default-row"}])
    store.table.query.return_value = probe

    async def search_scale(embedding, scale, fetch_k, **kwargs):
        return [{"id": f"result-{scale}"}]

    store._search_single_scale = search_scale
    worker_started = threading.Event()
    release_worker = threading.Event()

    def blocking_matcher(_result_lists):
        worker_started.set()
        if not release_worker.wait(timeout=5):
            raise TimeoutError("test did not release matcher worker")
        return {}

    monkeypatch.setattr(vector_store_module, "cross_scale_span_ids", blocking_matcher)
    with patch("app.services.vector_store.settings") as settings:
        settings.multi_scale_indexing_enabled = True
        settings.multi_scale_chunk_sizes = "768"
        settings.multi_scale_rrf_k = 60
        settings.search_semaphore_timeout_seconds = 30.0
        task = asyncio.create_task(
            store.search(embedding=[0.0] * 384, limit=5, hybrid=False)
        )
        try:
            assert await asyncio.to_thread(worker_started.wait, 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(store._acquire_search_slot(), timeout=0.05)
        finally:
            release_worker.set()

        slot = await asyncio.wait_for(store._acquire_search_slot(), timeout=3)
        slot.release()
