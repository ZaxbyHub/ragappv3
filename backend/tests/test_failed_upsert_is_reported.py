"""Regression checks for same-generation writes after a storage failure."""

from unittest.mock import AsyncMock, patch

import pytest

from app.services.vector_store import VectorStore, VectorStoreError
from tests.test_b04_extras import _DIM, _record

_FILE_ID = 8
_PREFIX = "8_eeee5555_"


@pytest.fixture
async def seeded_store(tmp_path):
    store = VectorStore(db_path=tmp_path / "lancedb")
    await store.init_table(_DIM)
    previous_records = [
        _record(f"{_PREFIX}default_{index}", _FILE_ID, f"old text {index}")
        for index in range(5)
    ]
    await store.add_chunks(previous_records, generation_prefix=_PREFIX)
    yield store, previous_records


async def test_failed_merge_does_not_add_a_second_copy(seeded_store):
    store, previous_records = seeded_store
    replacement_records = [
        {**record, "text": f"new text {index}"}
        for index, record in enumerate(previous_records)
    ]
    error = RuntimeError("injected merge write failure")
    with patch.object(store.table, "merge_insert") as merge:
        builder = merge.return_value.when_matched_update_all.return_value
        builder.when_not_matched_insert_all.return_value.execute = AsyncMock(
            side_effect=error
        )
        reported_error = None
        try:
            await store.add_chunks(replacement_records, generation_prefix=_PREFIX)
        except VectorStoreError as exc:
            reported_error = exc

    assert await store.count_by_file(str(_FILE_ID)) == 5
    assert reported_error is not None
    assert reported_error.__cause__ is error
    rows = await store.get_chunks_by_uid([record["id"] for record in previous_records])
    assert {row["id"]: row["text"] for row in rows} == {
        record["id"]: record["text"] for record in previous_records
    }


async def test_repeat_without_a_fault_replaces_the_rows(seeded_store):
    store, previous_records = seeded_store
    replacement_records = [
        {**record, "text": f"new text {index}"}
        for index, record in enumerate(previous_records)
    ]

    await store.add_chunks(replacement_records, generation_prefix=_PREFIX)

    assert await store.count_by_file(str(_FILE_ID)) == 5
    rows = await store.get_chunks_by_uid(
        [record["id"] for record in replacement_records]
    )
    assert {row["id"]: row["text"] for row in rows} == {
        record["id"]: record["text"] for record in replacement_records
    }
