"""AC7 behavioral coverage for issue #712 (NOT a frozen check file).

The frozen C7 check is a structural wiring scan (a production file outside
retrieval_evaluator.py contains the token ``fail_open``). This suite pins the
SURFACE it named: the telemetry counter, its /metrics exposition, the
empty→retry→empty path (one fail-open, both no-think controls on the retry),
and the recorder's thread-safety contract.
"""

import os
import sys
import threading
import types
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _mod in ("lancedb", "pyarrow"):
    if _mod not in sys.modules:
        try:
            __import__(_mod)
        except ImportError:
            sys.modules[_mod] = types.ModuleType(_mod)

if "lancedb.index" not in sys.modules:
    _ldb_idx = types.ModuleType("lancedb.index")
    _ldb_idx.FTS = type("FTS", (), {})
    _ldb_idx.IvfPq = type("IvfPq", (), {})
    sys.modules["lancedb.index"] = _ldb_idx

from app.services.retrieval_evaluator import RetrievalEvaluator
from app.services.telemetry import Telemetry, get_telemetry


class _ReasoningFakeClient:
    """Records every chat_completion call (kwargs AND max_tokens); models a
    thinking server that consumes the completion budget with reasoning unless
    the request disables it (mirrors the frozen C6 fake's semantics)."""

    def __init__(self, responses, model="some-reasoning-model", reasoning_effort="high"):
        self.responses = list(responses)
        self.calls = []
        self.model = model
        self.reasoning_effort = reasoning_effort

    async def chat_completion(self, messages, max_tokens=None, temperature=None, **kw):
        self.calls.append({**kw, "_max_tokens": max_tokens})
        return self.responses.pop(0)


async def test_each_fail_open_reason_records_and_exposes_on_metrics(tmp_path):
    # Superseded by #1397 AC3: the write-only class attribute moved to the telemetry counter family
    tel = Telemetry(enabled=True, registry_dir=tmp_path)
    await _exercise_all_fail_open_reasons(tel)


async def _exercise_all_fail_open_reasons(tel):
    with patch("app.services.telemetry._singleton", tel):
        # exception path
        class _Boom:
            async def chat_completion(self, *a, **k):
                raise RuntimeError("llm down")

        tel.reset()
        verdict = await RetrievalEvaluator(_Boom()).evaluate(
            "q", [{"text": "chunk"}]
        )
        assert verdict == "CONFIDENT"
        # unexpected-response path
        client = _ReasoningFakeClient(["I have no idea"])
        verdict = await RetrievalEvaluator(client).evaluate(
            "q", [{"text": "chunk"}]
        )
        assert verdict == "CONFIDENT"
        # empty-response path (empty → retry → empty)
        client2 = _ReasoningFakeClient(["", ""])
        verdict = await RetrievalEvaluator(client2).evaluate(
            "q", [{"text": "chunk"}]
        )
        assert verdict == "CONFIDENT"
    text = tel.metrics_text()
    assert 'ragapp_retrieval_evaluator_fail_open_total{reason="exception"} 1' in text
    assert 'ragapp_retrieval_evaluator_fail_open_total{reason="empty_response"} 1' in text
    assert (
        'ragapp_retrieval_evaluator_fail_open_total{reason="unexpected_response"} 1'
        in text
    )


async def test_empty_response_retries_once_with_widened_budget_and_gated_control():
    """The bounded retry (issue #712): re-assert reasoning_effort (omitting
    it would re-arm the client's "high"), widen the budget so a server that
    reasons anyway can finish, and add the template-level control ONLY for a
    family that documents it (the C12 family gate)."""
    qwen = _ReasoningFakeClient(["", "NO_MATCH"], model="qwen/qwen3.5")
    verdict = await RetrievalEvaluator(qwen).evaluate(
        "q", [{"text": "unrelated"}]
    )
    assert verdict == "NO_MATCH"
    assert len(qwen.calls) == 2
    first, retry = qwen.calls
    assert first.get("reasoning_effort") == "none"
    assert "chat_template_kwargs" not in first, "the primary call sends one control"
    assert first["_max_tokens"] == 64
    assert retry.get("reasoning_effort") == "none"
    assert retry["_max_tokens"] > first["_max_tokens"], "the retry widens the budget"
    assert retry.get("chat_template_kwargs") == {"enable_thinking": False}

    # A family with no documented template control is never handed one.
    other = _ReasoningFakeClient(["", "NO_MATCH"], model="llama3.1")
    assert await RetrievalEvaluator(other).evaluate(
        "q", [{"text": "unrelated"}]
    ) == "NO_MATCH"
    assert "chat_template_kwargs" not in other.calls[1], (
        "an undocumented per-family control must not be hard-coded "
        f"({other.calls[1]})"
    )
    assert other.calls[1]["_max_tokens"] > other.calls[0]["_max_tokens"]


async def test_empty_response_fails_open_exactly_once():
    # Superseded by #1397 AC3: the write-only class attribute moved to the telemetry counter family
    client = _ReasoningFakeClient(["", ""])
    tel = Telemetry(enabled=True, registry_dir=None)
    with patch("app.services.telemetry._singleton", tel):
        verdict = await RetrievalEvaluator(client).evaluate(
            "q", [{"text": "chunk"}]
        )
    assert verdict == "CONFIDENT"
    assert tel._evaluator_fail_opens == {"empty_response": 1}
    assert 'ragapp_retrieval_evaluator_fail_open_total{reason="empty_response"} 1' in tel.metrics_text()
    assert len(client.calls) == 2, "one primary + one bounded retry"


def test_evaluator_recorders_reach_the_live_singleton():
    tel = Telemetry(enabled=True, registry_dir=None)
    with patch("app.services.telemetry._singleton", tel):
        tel.record_evaluator_fail_open("exception")
        assert tel._evaluator_fail_opens == {"exception": 1}
    tel2 = get_telemetry()
    assert isinstance(tel2, Telemetry)


def test_runtime_error_during_flush_cannot_escape_concurrent_recorders(tmp_path):
    """AC3's class at stress depth: many threads recording while json.dumps
    is poisoned must not raise out of any recorder call."""
    tel = Telemetry(enabled=True, registry_dir=tmp_path)
    raised = []

    import app.services.telemetry as telemetry_module

    # Patch telemetry's module-local alias, NOT the stdlib json module:
    # telemetry does `import json`, so patching json.dumps would mutate it
    # process-wide for the duration (#931 review PRR-022).
    with patch.object(
        telemetry_module, "_dumps", side_effect=RuntimeError("dictionary changed size during iteration")
    ):
        def worker():
            try:
                for _ in range(50):
                    tel.record_embedding_cache(True)
                    tel.record_evaluator_fail_open("empty_response")
            except Exception as exc:  # noqa: BLE001
                raised.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert raised == [], f"recorder leaked an exception: {raised}"
    # Counters survived the poisoned flushes (mutations committed under lock).
    assert tel._embedding_cache_hits == 8 * 50
    assert tel._evaluator_fail_opens == {"empty_response": 8 * 50}


def test_record_evaluator_fail_open_validates_reason():
    tel = Telemetry(enabled=True, registry_dir=None)
    try:
        tel.record_evaluator_fail_open("not-a-reason")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown reason must raise ValueError")


def test_shard_io_releases_state_lock_and_flushes_concurrent_mutation(tmp_path):
    """Registry I/O must not hold the state lock, and updates arriving during
    that I/O must be included in the writer's next snapshot.

    This checks the current writer-coalescing contract: the first write is
    paused after snapshot capture, a second recorder updates state and marks a
    flush pending, then the writer persists that update in its follow-up pass.
    """
    tel = Telemetry(enabled=True, registry_dir=tmp_path)
    write_entered = threading.Event()
    release_write = threading.Event()
    original_write_text = type(tmp_path).write_text
    blocked_once = []

    class _LockCheckedCount(int):
        def __add__(self, other):
            assert tel._lock._is_owned(), (
                "embedding cache counter mutation must occur under "
                "Telemetry._lock"
            )
            return _LockCheckedCount(super().__add__(other))

    # Make the mutation itself observe lock ownership. This deterministically
    # fails if the recorder's critical section is changed to a no-op lock.
    tel._embedding_cache_hits = _LockCheckedCount(0)

    def _block_first_write(path, *args, **kwargs):
        if path.name == tel._shard_name + ".tmp" and not blocked_once:
            blocked_once.append(True)
            write_entered.set()
            if not release_write.wait(timeout=5):
                raise TimeoutError("test did not release the blocked shard write")
        return original_write_text(path, *args, **kwargs)

    worker = threading.Thread(target=tel.record_embedding_cache, args=(True,))
    with patch.object(type(tmp_path), "write_text", _block_first_write):
        worker.start()
        try:
            assert write_entered.wait(timeout=5), "the writer never reached shard I/O"

            # The writer has captured its first snapshot and is blocked in
            # filesystem I/O. The state lock must remain available to readers
            # and recorders during this interval.
            assert tel._lock.acquire(blocking=False), (
                "shard filesystem I/O must not hold Telemetry._lock"
            )
            tel._lock.release()

            # This update cannot enter the snapshot already being written. It
            # must mark another pass pending so it is persisted after release.
            tel.record_embedding_cache(True)
        finally:
            release_write.set()
            worker.join(timeout=5)

    assert not worker.is_alive(), "the shard writer did not finish after release"
    import json

    shard = tmp_path / tel._shard_name
    persisted = json.loads(shard.read_text(encoding="utf-8"))
    assert persisted["embedding_cache_hits"] == 2, (
        "the mutation recorded during shard I/O was not persisted by the "
        "writer's follow-up snapshot"
    )
