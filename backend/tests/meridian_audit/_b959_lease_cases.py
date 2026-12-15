"""Admission lease fixtures for the #1398 acceptance selectors."""

import asyncio
import time

import pytest

from app.services.admission import (
    AdmissionClass,
    AdmissionController,
    MemoryAdmissionStore,
    RedisAdmissionStore,
)


async def _case_ac03_cancelled_holder():
    store = MemoryAdmissionStore()
    controller = AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=0.3,
        instance_id="b959-ac03-release-order",
    )
    release_started = asyncio.Event()
    finish_release = asyncio.Event()
    original_release = store.release

    async def gated_release(key, holder):
        release_started.set()
        await finish_release.wait()
        await original_release(key, holder)

    store.release = gated_release

    async def hold_admission():
        async with controller.admit(AdmissionClass.EMBEDDING):
            await asyncio.Future()

    holder = asyncio.create_task(hold_admission())
    try:
        await asyncio.wait_for(_wait_for_occupancy(store, "embedding", 1), timeout=1.0)
        holder.cancel()
        await asyncio.wait_for(release_started.wait(), timeout=1.0)

        # Repeated cancellation must not let the caller finish while the
        # shielded store release still owns the admission slot.
        holder.cancel()
        await asyncio.sleep(0)
        completed_before_release = holder.done()
        finish_release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(holder, timeout=1.0)

        assert not completed_before_release, (
            "cancelled cleanup finished before store release"
        )
        assert await store.occupancy("embedding") == 0
        assert controller._active_leases == {}
        assert controller._local_actives == set()
    finally:
        finish_release.set()
        try:
            if not holder.done():
                holder.cancel()
            done, _ = await asyncio.wait({holder}, timeout=1.0)
            assert done, "AC3 holder did not stop during cleanup"
            await asyncio.gather(holder, return_exceptions=True)
        finally:
            await controller.shutdown()


async def _wait_for_occupancy(store, key, expected):
    while await store.occupancy(key) != expected:
        await asyncio.sleep(0)


async def _case_ac04_waiter_expiry():
    store = MemoryAdmissionStore()
    controller = AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=0.15,
        default_deadline=1.0,
        instance_id="b959-ac04-expiry-wakeup",
    )
    assert await store.try_acquire("embedding", "remote-holder", 0.15, 1)
    acquired = asyncio.Event()

    async def wait_for_admission():
        async with controller.admit(AdmissionClass.EMBEDDING):
            acquired.set()

    waiter = asyncio.create_task(wait_for_admission())
    try:
        # No release, additional arrival, or local store event occurs after
        # the initial failed acquisition. The controller must observe expiry.
        await asyncio.wait_for(acquired.wait(), timeout=0.75)
        await asyncio.wait_for(waiter, timeout=0.75)
    finally:
        if not waiter.done():
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiter, timeout=1.0)
        await controller.shutdown()


class _FakeRedisAdmissionClient:
    """Small deterministic Redis command surface for the real adapter."""

    def __init__(self):
        self.holders = {}
        self.refresh_started = asyncio.Event()
        self.allow_refresh = asyncio.Event()
        self.release_started = asyncio.Event()
        self.allow_release = asyncio.Event()
        self.acquire_calls = 0
        self.release_calls = 0
        self.refresh_calls = 0

    def _live(self, key):
        now = time.monotonic()
        entry = self.holders.setdefault(key, {})
        for holder, expires_at in tuple(entry.items()):
            if expires_at <= now:
                entry.pop(holder)
        return entry

    async def eval(self, script, key_count, *args):
        key = args[0]
        if script == RedisAdmissionStore._ACQUIRE_LUA:
            self.acquire_calls += 1
            budget, holder, ttl_seconds = int(args[1]), args[2], float(args[3])
            live = self._live(key)
            if budget > 0 and len(live) >= budget:
                return 0
            live[holder] = time.monotonic() + ttl_seconds
            return 1
        if script == RedisAdmissionStore._OCCUPANCY_LUA:
            return len(self._live(key))
        if script == RedisAdmissionStore._REFRESH_LUA:
            self.refresh_calls += 1
            self.refresh_started.set()
            await self.allow_refresh.wait()
            live = self._live(key)
            holder, ttl_seconds = args[1], float(args[2])
            if holder not in live:
                return 0
            live[holder] = time.monotonic() + ttl_seconds
            return 1
        if script == RedisAdmissionStore._SWEEP_LUA:
            entry = self.holders.setdefault(key, {})
            before = len(entry)
            self._live(key)
            return before - len(entry)
        raise AssertionError("unexpected Redis admission script")

    async def hdel(self, key, holder):
        self.release_calls += 1
        self.release_started.set()
        await self.allow_release.wait()
        return int(self.holders.setdefault(key, {}).pop(holder, None) is not None)

    async def aclose(self):
        return None


def _redis_controller(client, instance_id):
    store = RedisAdmissionStore.__new__(RedisAdmissionStore)
    store._redis = client
    controller = AdmissionController(
        budgets={"embedding": 1},
        class_budgets={AdmissionClass.EMBEDDING: "embedding"},
        store=store,
        ttl_seconds=0.15,
        default_deadline=1.0,
        instance_id=instance_id,
    )
    return store, controller


async def _case_ac05_cancelled_renewer():
    client = _FakeRedisAdmissionClient()
    store, controller = _redis_controller(client, "b959-ac05-renewer-cancel")
    holder_entered = asyncio.Event()
    holder_cleanup_started = asyncio.Event()
    finish_holder_cleanup = asyncio.Event()
    contender_entered = asyncio.Event()

    async def hold_slot():
        async with controller.admit(AdmissionClass.EMBEDDING):
            holder_entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                holder_cleanup_started.set()
                await finish_holder_cleanup.wait()
                raise

    async def contend():
        async with controller.admit(AdmissionClass.EMBEDDING):
            contender_entered.set()

    holder = asyncio.create_task(hold_slot())
    contender = None
    try:
        await asyncio.wait_for(holder_entered.wait(), timeout=1.0)
        await asyncio.wait_for(client.refresh_started.wait(), timeout=1.0)
        contender = asyncio.create_task(contend())
        await asyncio.wait_for(
            _wait_for_queue_depth(controller, AdmissionClass.EMBEDDING, 1),
            timeout=1.0,
        )

        renewer = next(iter(controller._active_leases.values()))._renewer
        assert renewer is not None and not renewer.done()
        renewer.cancel()
        await asyncio.wait_for(holder_cleanup_started.wait(), timeout=1.0)
        await asyncio.sleep(0)
        assert not client.release_started.is_set(), (
            "the Redis lease was relinquished before cooperative holder cleanup"
        )
        assert not contender_entered.is_set(), (
            "the contender entered while the holder was still cleaning up"
        )

        finish_holder_cleanup.set()
        await asyncio.wait_for(client.release_started.wait(), timeout=1.0)
        assert not contender_entered.is_set(), (
            "the contender entered before Redis confirmed lease release"
        )
        client.allow_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(holder, timeout=1.0)
        await asyncio.wait_for(contender_entered.wait(), timeout=1.0)
        await asyncio.wait_for(contender, timeout=1.0)
        assert client.release_calls == 2
        assert await store.occupancy("embedding") == 0
    finally:
        finish_holder_cleanup.set()
        client.allow_refresh.set()
        client.allow_release.set()
        for task in (holder, contender):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (holder, contender) if task is not None),
            return_exceptions=True,
        )
        await controller.shutdown()


async def _wait_for_queue_depth(controller, admission_class, expected):
    while await controller.queue_depth(admission_class) != expected:
        await asyncio.sleep(0)


async def _case_ac05_normal_release():
    client = _FakeRedisAdmissionClient()
    client.allow_refresh.set()
    client.allow_release.set()
    _, controller = _redis_controller(client, "b959-ac05-normal-release")
    after_block_ran = False

    async def finish_normally():
        nonlocal after_block_ran
        async with controller.admit(AdmissionClass.EMBEDDING):
            await asyncio.wait_for(client.refresh_started.wait(), timeout=1.0)
        after_block_ran = True

    task = asyncio.create_task(finish_normally())
    try:
        await asyncio.wait_for(task, timeout=1.0)
        assert after_block_ran is True
        assert client.release_calls == 1
        assert client.refresh_calls >= 1
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await controller.shutdown()
