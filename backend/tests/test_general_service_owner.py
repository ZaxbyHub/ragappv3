"""Single-worker recovery reserves the store until its startup and drains finish."""

from __future__ import annotations

import asyncio
import threading

import pytest

from general_chat import main
from general_chat.service_owner import service_owner
from general_chat.store import GeneralStore


def test_service_reservation_is_per_store_and_does_not_block_chat_writes(tmp_path):
    first = GeneralStore(tmp_path)
    same = GeneralStore(tmp_path)
    other = GeneralStore(tmp_path / "other")
    with service_owner(first):
        with pytest.raises(RuntimeError, match="already owns"):
            with service_owner(same):
                pytest.fail("Two service instances owned the same store")
        with service_owner(other):
            thread = first.create_thread("owner")
            assert first.get_thread("owner", thread["id"]) is not None
            assert other.get_thread("owner", thread["id"]) is None
    with service_owner(same):
        assert same.get_thread("owner", thread["id"]) is not None


@pytest.mark.asyncio
async def test_competing_startup_stops_before_recovery_and_releases_on_failure(tmp_path, monkeypatch):
    store = GeneralStore(tmp_path)
    calls = []

    def failed_recovery():
        calls.append("recover")
        raise RuntimeError("Synthetic startup failure")

    monkeypatch.setattr(main, "_store", lambda: store)
    monkeypatch.setattr(store, "replay_deletions", failed_recovery)
    with service_owner(GeneralStore(tmp_path)):
        with pytest.raises(RuntimeError, match="already owns"):
            async with main.lifespan(main.app):
                pytest.fail("A second coordinator started")
    assert calls == []
    with pytest.raises(RuntimeError, match="Synthetic startup failure"):
        async with main.lifespan(main.app):
            pytest.fail("A failed recovery cannot serve requests")
    assert calls == ["recover"]
    with service_owner(GeneralStore(tmp_path)):
        assert store.root.is_dir()


@pytest.mark.asyncio
async def test_cancelled_startup_waits_for_pending_recovery_before_releasing(tmp_path, monkeypatch):
    store = GeneralStore(tmp_path)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    released = threading.Event()
    settled = threading.Event()

    def recover(_store):
        loop.call_soon_threadsafe(started.set)
        try:
            assert released.wait(6)
        finally:
            settled.set()

    async def startup():
        async with main.lifespan(main.app):
            pytest.fail("Startup was cancelled")

    monkeypatch.setattr(main, "_store", lambda: store)
    monkeypatch.setattr(main, "recover_interrupted_turns", recover)
    task = asyncio.create_task(startup())
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(RuntimeError, match="already owns"):
            with service_owner(GeneralStore(tmp_path)):
                pytest.fail("The old recovery still owns the store")
    finally:
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 4)
    assert settled.is_set()
    with service_owner(GeneralStore(tmp_path)):
        assert store.root.is_dir()
