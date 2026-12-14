"""Real budget-one coverage for nested embedding admission (#1398)."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.routes import eval as eval_routes
from app.config import settings
from app.services import admission as admission_module
from app.services import memory_store
from app.services.admission import (
    AdmissionClass,
    AdmissionController,
    AdmissionRejected,
    MemoryAdmissionStore,
    bounded_embedding_deadline,
    mark_embedding_admission,
)


class _CountingStore(MemoryAdmissionStore):
    def __init__(self):
        super().__init__()
        self.attempts = 0

    async def try_acquire(self, key, holder, ttl_seconds, budget):
        self.attempts += 1
        return await super().try_acquire(key, holder, ttl_seconds, budget)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, 5.0), (0.0, 0.0), (12.0, 12.0), (90.0, 60.0)],
)
def test_provider_deadline_preserves_explicit_zero_and_caps_wait(configured, expected):
    assert bounded_embedding_deadline(configured) == expected


@pytest.mark.parametrize("configured, expected", [(None, 5.0), (0.0, 0.0)])
@pytest.mark.parametrize("error", [AdmissionRejected("queue_full"), TimeoutError()])
async def test_eval_admission_failure_skips_provider(
    monkeypatch, configured, expected, error
):
    observed = []

    @asynccontextmanager
    async def denied():
        raise error
        yield

    class RejectingController:
        def admit(self, admission_class, *, deadline):
            observed.append((admission_class, deadline))
            return denied()

    embedding = SimpleNamespace(embed_single=AsyncMock())
    monkeypatch.setattr(eval_routes, "get_admission_controller", RejectingController)
    monkeypatch.setattr(settings, "admission_deadline_seconds", configured)

    assert (
        await eval_routes._calculate_answer_similarity("answer", "truth", embedding)
        is None
    )
    assert observed == [(AdmissionClass.EMBEDDING, expected)]
    embedding.embed_single.assert_not_awaited()


class _Embedding:
    def __init__(self, store):
        self.store = store
        self.calls = []

    async def embed_single(self, text):
        assert await self.store.occupancy("embedding") == 1
        self.calls.append(("query", text))
        return [1.0, 0.0]

    async def embed_passage_with_label(self, text):
        assert await self.store.occupancy("embedding") == 1
        self.calls.append(("passage", text))
        return [0.0, 1.0], "pinned-model"


def _controller(store):
    return AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=1.0,
        default_deadline=0.2,
        instance_id="issue-1398-scope",
    )


async def test_nested_query_and_labelled_passage_reuse_one_real_slot(monkeypatch):
    store = _CountingStore()
    controller = _controller(store)
    embedding = _Embedding(store)
    memory = memory_store.MemoryStore(pool=object(), embedding_service=embedding)
    monkeypatch.setattr(memory_store, "get_admission_controller", lambda: controller)

    try:
        async with controller.admit(AdmissionClass.EMBEDDING) as lease:
            with mark_embedding_admission(lease):
                assert await memory.embed_query("query") == [1.0, 0.0]
                assert await memory._embed_text_with_outcome("passage") == (
                    [0.0, 1.0],
                    "ok",
                    "pinned-model",
                )
                assert store.attempts == 1
        assert embedding.calls == [("query", "query"), ("passage", "passage")]
        assert await store.occupancy("embedding") == 0
    finally:
        await controller.shutdown()


async def test_child_task_cannot_borrow_parent_embedding_slot(monkeypatch):
    store = _CountingStore()
    controller = _controller(store)
    embedding = _Embedding(store)
    memory = memory_store.MemoryStore(pool=object(), embedding_service=embedding)
    monkeypatch.setattr(memory_store, "get_admission_controller", lambda: controller)
    monkeypatch.setattr(memory_store.settings, "admission_deadline_seconds", 0.2)

    try:
        async with controller.admit(AdmissionClass.EMBEDDING) as lease:
            with mark_embedding_admission(lease):
                child = asyncio.create_task(memory.embed_query("child"))
                assert await asyncio.wait_for(child, 0.8) is None
                assert embedding.calls == []
        assert await memory.embed_query("after-release") == [1.0, 0.0]
        assert embedding.calls == [("query", "after-release")]
    finally:
        await controller.shutdown()


async def test_cancellation_as_release_finishes_is_not_lost():
    store = _CountingStore()
    controller = _controller(store)
    release_started = asyncio.Event()
    finish_release = asyncio.Event()
    original_release = store.release

    async def gated_release(key, holder):
        release_started.set()
        await finish_release.wait()
        await original_release(key, holder)

    store.release = gated_release
    try:
        async with controller.admit(AdmissionClass.EMBEDDING) as lease:
            caller = asyncio.create_task(lease.release())
            await asyncio.wait_for(release_started.wait(), 0.8)
            release_task = lease._release_task
            assert release_task is not None
            release_task.add_done_callback(lambda _: caller.cancel())
            finish_release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(caller, 0.8)
        assert await store.occupancy("embedding") == 0
    finally:
        finish_release.set()
        await controller.shutdown()


async def test_cancelled_backfill_row_is_counted_failed(monkeypatch):
    class _RowConnection:
        def execute(self, *_args):
            return self

        def fetchall(self):
            return [(7, "passage")]

    class _Pool:
        def __init__(self):
            self.connection = _RowConnection()

        async def get_connection_async(self):
            return self.connection

        def release_connection(self, connection):
            assert connection is self.connection

    memory = memory_store.MemoryStore(pool=_Pool(), embedding_service=object())
    monkeypatch.setattr(memory, "_has_embedding_columns", lambda _conn: True)

    async def cancelled_embed(_memory_id, _text):
        raise asyncio.CancelledError

    monkeypatch.setattr(memory, "embed_and_store", cancelled_embed)
    first = await memory.backfill_missing_embeddings(batch_size=1)
    assert first == {"processed": 0, "skipped": 0, "failed": 1, "total": 1}


async def test_slow_store_release_detaches_until_store_confirms_release():
    store = _CountingStore()
    controller = AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=0.6,
        default_deadline=1.0,
        instance_id="issue-1398-detached-release",
    )
    release_started = asyncio.Event()
    finish_release = asyncio.Event()
    contender_entered = asyncio.Event()
    finish_contender = asyncio.Event()
    original_release = store.release

    async def gated_release(key, holder):
        release_started.set()
        await finish_release.wait()
        await original_release(key, holder)

    async def contend():
        async with controller.admit(AdmissionClass.EMBEDDING):
            contender_entered.set()
            await finish_contender.wait()

    store.release = gated_release
    contender = None
    try:
        async with controller.admit(AdmissionClass.EMBEDDING) as lease:
            await asyncio.wait_for(lease.release(), timeout=0.8)
            await asyncio.wait_for(release_started.wait(), timeout=0.2)
            assert controller.degraded
            detached = lease._detached_release_task
            assert detached is not None and not detached.done()
            assert await store.occupancy("embedding") == 1

            contender = asyncio.create_task(contend())
            for _ in range(100):
                if await controller.queue_depth(AdmissionClass.EMBEDDING) == 1:
                    break
                await asyncio.sleep(0)
            assert await controller.queue_depth(AdmissionClass.EMBEDDING) == 1
            assert not contender_entered.is_set()

            # Isolate the detached-completion wakeup from the periodic retry.
            for _ in range(100):
                if not controller.hub.pump_scheduled:
                    break
                await asyncio.sleep(0)
            assert not controller.hub.pump_scheduled
            controller.hub.cancel_retry_timer()
            finish_release.set()
            await asyncio.wait_for(contender_entered.wait(), timeout=0.5)
            await asyncio.sleep(0)
            assert lease._detached_release_task is None
        finish_contender.set()
        await asyncio.wait_for(contender, timeout=0.5)
        assert await store.occupancy("embedding") == 0
    finally:
        finish_release.set()
        finish_contender.set()
        if contender is not None and not contender.done():
            contender.cancel()
            await asyncio.gather(contender, return_exceptions=True)
        await controller.shutdown()


async def test_completed_release_at_timeout_does_not_mark_store_degraded(monkeypatch):
    store = _CountingStore()
    controller = _controller(store)
    original_wait_for = asyncio.wait_for

    async def timeout_after_completion(awaitable, timeout):
        await awaitable
        raise asyncio.TimeoutError

    try:
        async with controller.admit(AdmissionClass.EMBEDDING) as lease:
            monkeypatch.setattr(admission_module.asyncio, "wait_for", timeout_after_completion)
            try:
                await lease.release()
            finally:
                monkeypatch.setattr(admission_module.asyncio, "wait_for", original_wait_for)
            assert not controller.degraded
            assert await store.occupancy("embedding") == 0
    finally:
        await controller.shutdown()


async def test_retry_timer_is_bounded_and_cleared_after_waiters_drain():
    store = _CountingStore()
    controller = AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=0.3,
        default_deadline=0.8,
        instance_id="issue-1398-retry-timer",
    )
    assert await store.try_acquire("embedding", "remote", 0.3, 1)

    async def wait_for_slot():
        async with controller.admit(AdmissionClass.EMBEDDING):
            return True

    waiter = asyncio.create_task(wait_for_slot())
    try:
        for _ in range(100):
            if controller.hub.retry_handle is not None:
                break
            await asyncio.sleep(0)
        assert controller.hub.retry_handle is not None
        attempts_before = store.attempts
        await asyncio.sleep(0.12)
        assert store.attempts - attempts_before <= 10
        assert await asyncio.wait_for(waiter, timeout=0.6)
        for _ in range(100):
            if controller.hub.retry_handle is None:
                break
            await asyncio.sleep(0)
        assert controller.hub.retry_handle is None
    finally:
        if not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        await controller.shutdown()
        assert controller.hub.retry_handle is None


async def test_shutdown_clears_retry_timer_with_waiter_still_blocked():
    store = _CountingStore()
    controller = AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=5.0,
        default_deadline=2.0,
        instance_id="issue-1398-retry-shutdown",
    )
    assert await store.try_acquire("embedding", "remote", 5.0, 1)

    async def wait_for_slot():
        async with controller.admit(AdmissionClass.EMBEDDING):
            return True

    waiter = asyncio.create_task(wait_for_slot())
    try:
        for _ in range(100):
            if controller.hub.retry_handle is not None:
                break
            await asyncio.sleep(0)
        assert controller.hub.retry_handle is not None
        await controller.shutdown()
        with pytest.raises(AdmissionRejected):
            await asyncio.wait_for(waiter, timeout=0.5)
        for _ in range(100):
            if controller.hub.retry_handle is None:
                break
            await asyncio.sleep(0)
        assert controller.hub.retry_handle is None
    finally:
        if not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        await controller.shutdown()
        await store.release("embedding", "remote")


async def test_cancelled_replacement_renewer_stops_without_third_heartbeat():
    store = _CountingStore()
    controller = AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=0.15,
        default_deadline=1.0,
        instance_id="issue-1398-second-renewer-cancel",
    )
    entered = asyncio.Event()
    refresh_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    lease_box = []
    original_refresh = store.refresh
    refresh_calls = 0

    async def observed_refresh(key, holder, ttl_seconds):
        nonlocal refresh_calls
        refresh_calls += 1
        refresh_started.set()
        return await original_refresh(key, holder, ttl_seconds)

    store.refresh = observed_refresh

    async def holder():
        async with controller.admit(AdmissionClass.EMBEDDING) as lease:
            lease_box.append(lease)
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cleanup_started.set()
                await finish_cleanup.wait()
                raise

    task = asyncio.create_task(holder())
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
        await asyncio.wait_for(refresh_started.wait(), timeout=0.5)
        lease = lease_box[0]
        original = lease._renewer
        assert original is not None
        original.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=0.5)
        replacement = lease._renewer
        assert replacement is not None and replacement is not original
        assert lease._replacement_renewal_started
        replacement.cancel()
        await asyncio.wait_for(replacement, timeout=0.5)
        refreshes_after_cancel = refresh_calls
        await asyncio.sleep(0.08)
        assert controller.degraded
        assert not task.done(), "replacement cancellation must not re-cancel its owner"
        assert refresh_calls == refreshes_after_cancel
        assert lease._renewer is replacement and replacement.done()
        finish_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=0.5)
        assert await store.occupancy("embedding") == 0
    finally:
        finish_cleanup.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await controller.shutdown()
