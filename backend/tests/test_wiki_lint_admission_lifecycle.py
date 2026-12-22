"""Admission-lifecycle companion pins for the wiki lint run route
(issue #1117; complements the frozen test_wiki_lint_admission.py).

The frozen file pins the admission CONTRACT (bound read at request time,
excess rejected 503-family at admission time, within-bound bursts
succeed). These companions pin the RELEASE LIFECYCLE the reviews required:

- cancelling the await mid-scan holds the slot until the worker finishes
  (then a subsequent request admits);
- a scan that RAISES still releases its slot;
- a construction/submission failure before the done-callback registration
  rolls the admission back;
- a worker completing AFTER its loop closed still releases (the release is
  loop-lifecycle-independent: it always runs on the worker thread under
  the admission lock);
- the default bound is 2 (the dual-vault frontend flow,
  wiki-jobs-ui-checks.test.tsx, must keep succeeding).

Process hygiene (final-critic B-1): run_lint is patched via
patch.object + addCleanup so the REAL WikiLinter.run_lint is restored for
every later suite in the same process, and the module admission counter
is reset in cleanup — this file must not change what other test files see.
"""

import asyncio
import sqlite3
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import app.api.routes.wiki as wiki_route
from app.services.wiki_linter import WikiLinter

SCAN_SECONDS = 0.6


def _slow_run_lint(self, vault_id):
    time.sleep(SCAN_SECONDS)
    return []


def _failing_run_lint(self, vault_id):
    time.sleep(0.05)
    raise RuntimeError("scan exploded")


class R:
    vault_id = 1


async def _allow(user, res, rid, action):
    return True


def _drive(coro):
    return asyncio.run(coro)


class TestAdmissionLifecycle(unittest.TestCase):
    def setUp(self):
        # Reset the module counter between tests; each test drives its own
        # event loop, so releases from earlier tests' loops must not leak
        # into this one's expectations.
        wiki_route._wiki_lint_in_flight = 0

    def _stub_scan(self, fn):
        """Patch WikiLinter.run_lint for THIS test only (restored on
        cleanup — a bare assignment would leak the stub into every later
        suite in the same process)."""
        patcher = patch.object(WikiLinter, "run_lint", fn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _reset_counter(self):
        def _reset():
            wiki_route._wiki_lint_in_flight = 0
        self.addCleanup(_reset)

    def _invoke(self):
        return wiki_route.run_wiki_lint(
            R(), db=sqlite3.connect(":memory:"), user={"id": 1},
            evaluate=_allow, _csrf_token="x",
        )

    def test_cancel_mid_scan_holds_slot_until_worker_finishes(self):
        self._stub_scan(_slow_run_lint)
        self._reset_counter()

        async def scenario():
            first = asyncio.create_task(self._invoke())
            await asyncio.sleep(0.1)  # first scan now running on the worker
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            # The handler is gone but the worker still occupies the scan:
            # with the default bound 2 one more request admits, a third is
            # rejected while both slots are held.
            second = asyncio.create_task(self._invoke())
            with patch.object(
                wiki_route, "_WIKI_LINT_MAX_CONCURRENT_RUNS", 2
            ):
                third = asyncio.create_task(self._invoke())
                await asyncio.sleep(0.05)
                with self.assertRaises(Exception) as ctx:
                    await third
                self.assertEqual(
                    ctx.exception.status_code if hasattr(ctx.exception, "status_code") else -1, 503
                )
                await second
            # After the cancelled scan's worker ACTUALLY finishes, the slot
            # it held is released: a fresh request admits under bound 1.
            await asyncio.sleep(SCAN_SECONDS)
            with patch.object(
                wiki_route, "_WIKI_LINT_MAX_CONCURRENT_RUNS", 1
            ):
                await self._invoke()
                self.assertEqual(wiki_route._wiki_lint_in_flight, 0)

        _drive(scenario())

    def test_failing_scan_releases_slot(self):
        self._stub_scan(_failing_run_lint)
        self._reset_counter()

        async def scenario():
            with self.assertRaises(RuntimeError):
                await self._invoke()
            await asyncio.sleep(0.1)  # worker finished; callback released
            self.assertEqual(wiki_route._wiki_lint_in_flight, 0)
            # The slot is free again: a follow-up request admits and the
            # release settles back to zero.
            self._stub_scan(_slow_run_lint)
            await self._invoke()
            await asyncio.sleep(0.1)
            self.assertEqual(wiki_route._wiki_lint_in_flight, 0)

        _drive(scenario())

    def test_setup_failure_rolls_admission_back(self):
        self._stub_scan(_slow_run_lint)
        # WikiStore construction blows up BEFORE the executor submission:
        # no future owns the release, so the route must roll back itself.
        real_store = wiki_route.WikiStore

        def boom(_db):
            raise ValueError("no store for you")

        wiki_route.WikiStore = boom
        self.addCleanup(setattr, wiki_route, "WikiStore", real_store)

        async def scenario():
            with self.assertRaises(ValueError):
                await self._invoke()

        _drive(scenario())
        self.assertEqual(wiki_route._wiki_lint_in_flight, 0)

    def test_worker_completing_after_loop_close_releases(self):
        self._stub_scan(_slow_run_lint)
        self._reset_counter()

        async def scenario():
            return await self._invoke()

        with closing(asyncio.new_event_loop()) as loop:
            result = loop.run_until_complete(scenario())
        self.assertIn("findings", result)
        self.assertEqual(wiki_route._wiki_lint_in_flight, 0)

        # Hold a real scan across loop closure. Settling the handler must
        # leave the slot occupied until the worker's done callback runs.
        finish_scan = threading.Event()
        released_by_test = False
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                with closing(asyncio.new_event_loop()) as loop:
                    started = asyncio.Event()

                    def gated_scan(_linter, _vault_id):
                        nonlocal released_by_test
                        loop.call_soon_threadsafe(started.set)
                        released_by_test = finish_scan.wait(timeout=30)
                        return []

                    with (
                        patch.object(
                            wiki_route, "_wiki_lint_executor", return_value=executor
                        ),
                        patch.object(WikiLinter, "run_lint", gated_scan),
                    ):
                        handler = loop.create_task(self._invoke())
                        try:
                            loop.run_until_complete(
                                asyncio.wait_for(started.wait(), timeout=30)
                            )
                        finally:
                            handler.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                loop.run_until_complete(handler)
                self.assertEqual(wiki_route._wiki_lint_in_flight, 1)
            finally:
                finish_scan.set()

        # Executor shutdown joins the worker, including its done callback.
        self.assertTrue(released_by_test, "worker timed out before test release")
        self.assertEqual(
            wiki_route._wiki_lint_in_flight, 0,
            "closed-loop completion must still release the slot",
        )
        # A fresh loop admits again (embedded/multi-cycle server).
        with closing(asyncio.new_event_loop()) as loop:
            loop.run_until_complete(scenario())
        self.assertEqual(wiki_route._wiki_lint_in_flight, 0)

    def test_default_bound_is_two(self):
        # The dual-vault frontend flow (start lint A, switch vaults, start
        # lint B) must keep succeeding without a 503: the default admits
        # exactly two concurrent runs.
        self.assertEqual(wiki_route._WIKI_LINT_MAX_CONCURRENT_RUNS, 2)


if __name__ == "__main__":
    unittest.main()
