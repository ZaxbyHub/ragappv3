"""Regression coverage for the Wiki lint lifecycle fixture (issue #1467)."""

import asyncio
import gc
import unittest

from test_wiki_lint_admission_lifecycle import TestAdmissionLifecycle as _Lifecycle


def test_lint_lifecycle_does_not_leak_pending_task(monkeypatch):
    new_event_loop = asyncio.new_event_loop
    diagnostics = []
    loops = []

    def record_exception(_loop, context):
        diagnostics.append(context["message"])

    def observed_event_loop():
        loop = new_event_loop()
        loop.set_exception_handler(record_exception)
        loops.append(loop)
        return loop

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "new_event_loop", observed_event_loop)
        case = _Lifecycle("test_worker_completing_after_loop_close_releases")
        result = case.run(unittest.TestResult())
        # Collect while these loops still have their own diagnostic handler.
        gc.collect()

    assert result.testsRun == 1
    assert result.wasSuccessful(), result.errors + result.failures
    assert diagnostics == []
    assert loops and all(loop.is_closed() for loop in loops)
