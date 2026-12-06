# Sanitizer responsiveness bound and executor isolation (#1215)

## What changed

- **The quadratic opener scans are gone.** The `<think ...>` and
  `<answer ...>` opener scans used to retry `[^>]*` from every `<think` or `<answer` prefix. On
  text with many such prefixes and no `>` after them (`'<think ' * N`, `'<think<' * N`,
  `'<answer ' * N`), the cost was quadratic. They now find each tag head once and look up the next
  `>`. At 262,144 characters on Python 3.11, each of these shapes went from about 5-6 s to under
  5 ms. Before the change, that time was a single GIL-held regex call, so the event loop froze
  even though the pass ran on a worker thread.
- **No size cap is involved.** `LLMClient` does not cap provider bodies. 262,144 characters is the
  assistant-content cap of chat.py's durable write routes at default settings
  (`_effective_assistant_cap()`); the tests and figures here use it only as a representative large
  size. The bound holds because every pass is now linear in its input: a reviewer's off-loop probe
  on PR #1290 at 20 MB kept event-loop heartbeat gaps at 108-178 ms.
- **Shorter steps that hold the GIL, and faster line walks.** The `_lhs` scan no longer uses a
  lookbehind pattern, which made the regex engine skip its fast literal search. That scan took
  about 37 ms on a 2 MB answer and now takes about 2 ms. Lines without a fence marker now skip the
  per-line container parse. At 262,144 characters, blank lines went from 0.21 s to 0.06 s, and a
  reasoning block of list markers went from 0.085 s to 0.005 s.
- **Output is unchanged.** A frozen corpus of 458 cases, generated from the unmodified sanitizer,
  must match byte for byte. The corpus has hand-written cases and 400 seeded token mixes. Seven
  further cases, also taken from the unmodified sanitizer, pin the rule that a `_lhs` preceded by a
  word character (ASCII, Latin-1, CJK or digit) does not open a block nested in a
  `Thinking Process:` block. A differential fuzz of 600,000 random marker-token strings against
  the old implementation found no difference. The fuzz is not part of the suite.
- **The sanitizer has its own worker pool.** `LLMClient` used `asyncio.to_thread`, which shares the
  default executor with handler SQL dispatch. It now sanitizes on a dedicated pool: 2 workers,
  threads named `llm-sanitize`, created lazily. This covers the non-stream completion and the
  stream path's JSON-body branch. Concurrent completions can therefore no longer queue a handler's
  `asyncio.to_thread` SQL work behind sanitizer passes. Lifespan shutdown releases the pool with
  `shutdown(wait=False, cancel_futures=True)`; the pool is recreated lazily on next use.
- **Shutdown semantics for queued passes.** A sanitizer pass still waiting for a worker when
  shutdown releases the pool is cancelled, and the request awaiting it receives
  `asyncio.CancelledError`. A pass that is already running finishes normally. Shutdown runs after
  uvicorn has drained requests, so this affects only requests still in flight at that point.

## Why

Issue #1215 found that off-loop dispatch (#1209) alone does not keep the API responsive.
CPython's `re` holds the GIL for an entire `finditer` step or `sub` pass, so one adversarial
provider answer could freeze the event loop for seconds. The dispatch also occupied workers in
the executor that every handler uses for SQLite work.

## Tests

- `backend/tests/test_sanitizer_responsiveness_bound.py` runs the production `chat_completion`
  dispatch on adversarial shapes while a 5 ms heartbeat runs on the loop. It asserts that the loop
  is never silent for more than 250 ms while the sanitizer runs, and that each pass takes under 3 s.
- `backend/tests/test_sanitizer_characterization.py` checks the frozen corpus in
  `backend/tests/fixtures/sanitizer_characterization_1215.json`.
- `backend/tests/test_sanitizer_executor_isolation.py` runs against a 2-worker default executor
  and asserts that a handler-style `asyncio.to_thread` SQL call still finishes within 250 ms. The
  held-passes test proves executor isolation; the real-adversarial-passes test pins the linear
  sanitizer. A third test pins pool shutdown: lazy recreation, a working dispatch afterwards, and
  `CancelledError` for a queued pass.

## Not changed

- The `chat.py` sanitizer dispatches still use `asyncio.to_thread`. Those call sites belong to
  #1202. With the linear sanitizer they hold a default-executor worker only briefly.
- `vision_evidence.py` and `wiki_curator_client.py` still call the sanitizer on the event loop.
  Their cost is now linear in the input, and vision input is capped at 128,000 characters.
- A running pass still cannot be cancelled; an abandoned pass runs to completion.

## Migration

None. There are no settings, schema or API changes.
