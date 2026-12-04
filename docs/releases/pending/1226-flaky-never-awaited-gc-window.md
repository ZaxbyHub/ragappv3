# Never-awaited warning checks no longer count other tests' AsyncMock garbage (#1226)

## What changed

Four tests that call `gc.collect()` INSIDE a
`warnings.catch_warnings(record=True)` block and then fail on any
"never awaited" RuntimeWarning now:

1. run a bare `gc.collect()` BEFORE the capture window (not inside any
   `catch_warnings` block), so garbage left by earlier tests is finalized
   outside this test's window, and
2. count every never-awaited coroutine in the window EXCEPT
   `AsyncMockMixin._execute_mock_call`, using
   `conftest.never_awaited_warning_match` — the same predicate and the same
   single exemption the #565 session gate in `backend/tests/conftest.py`
   applies.

The four tests:

- `backend/tests/test_c08_admission_rejected_cleanup.py::test_rejection_leaves_no_unawaited_embed_coroutines`
- `backend/tests/test_issue558_c13_stub_query_chain.py::test_stub_query_chain_runs_on_builder_without_never_awaited_warning`
- `backend/tests/test_issue558_c13_real_table_primary_query.py::test_real_table_primary_query_finds_sentinel_beyond_fallback_window`
- `backend/tests/test_safe_concurrent_ingestion.py::test_start_publication_failure_rolls_back_and_can_retry`
  (its assertion also now reports the offending warning messages instead
  of a bare `any(...)` failure).

The "admission-cleanup load sensitivity" row of the #1101 flake signature
table in `.agents/skills/ci-compatibility-audit/SKILL.md` now records the
diagnosed mechanism and the runs that showed it, in place of "Mechanism
undiagnosed". Its signature and discriminator markers are unchanged, so the
`backend/tests/test_1101_flake_signature_table.py` content pin still passes.

## Why

None of these tests creates an `AsyncMock` inside its capture window. The
`coroutine 'AsyncMockMixin._execute_mock_call' was never awaited` warnings
seen in CI are un-awaited mock coroutines leaked by EARLIER tests on the
same xdist worker, held alive in reference cycles, and finalized by the
victim test's in-window `gc.collect()`. That is order-dependent cross-test
pollution misattributed to unrelated PRs. Observed failures:

- c08 test: PR #1139 (run 43727991627, four `_execute_mock_call`
  warnings — the run issue #1226 cites).
- #558 stub-chain test: PR #1172 (run 46003734704 attempt 1, two
  `_execute_mock_call` warnings).
- #558 real-table test: PR #1218 (run 46069326250 attempt 1, two
  `_execute_mock_call` warnings).
- `test_safe_concurrent_ingestion.py` publication-rollback test: this PR's
  own Backend run at bb2e3577 (run 46154287019, failed at
  `tests/test_safe_concurrent_ingestion.py:130`). Its bare `any(...)`
  assertion printed no warning text, so the log does not name the
  coroutine; the same failure reproduces locally when cyclic `AsyncMock`
  coroutines are left for its in-window `gc.collect()` (see Verification).

Issue #1226 names only the c08 test; the other three carry the identical
in-window shape and are fixed in the same change.

Deny-list instead of an own-qualname allow-list: an allow-list (for
example lancedb's `AsyncTable.search` qualname) silently stops counting
anything if the library renames its coroutines, and misses a regression
that drops a differently-named coroutine. The deny-list keeps every
never-awaited coroutine in scope except the one mock-internal name the
session gate already exempts.

## Verification

Executed on Python 3.11 with a one-process ordered run
(`-p no:randomly -p no:xdist`), seeding garbage with automatic GC disabled
so the victim's explicit collect is the one that finalizes it:

- Seed of four cyclic `AsyncMock()()` coroutines, then each of the four
  tests: all pass (before this change the
  `test_safe_concurrent_ingestion.py` test failed at line 130 exactly as in
  CI).
- Seed of one cyclic REAL (non-mock) never-awaited coroutine, then each of
  the four tests: the test passes and the #565 session gate fails the run
  (`issue #565 gate: 1 never-awaited coroutine warning(s) recorded`,
  exit 4). Before this change the three earlier-edited tests swallowed it
  (2 passed, exit 0).
- Base-RED behaviour is preserved: with the #713 defect re-introduced the
  c08 test fails on
  `coroutine 'RAGEngine.query.<locals>._embed_one' was never awaited`;
  with the #558 base chain re-introduced both #558 tests fail
  (`assert False is True`), and their deny-list counts the abandoned
  `_StubTable.search` / `AsyncTable.search` coroutine on its own.

## Migration steps

None — test-only and docs-only change; no runtime, config, API, or schema
surface is touched.

## Known caveats

- `backend/tests/test_c08_residual_seams.py` (lines 620-673) uses the same
  unscoped any-"never awaited" filter inside its own capture block but
  makes no explicit `gc.collect()` call, so foreign garbage reaches it only
  if automatic GC happens to run inside that window. It is unchanged here
  and recorded in the PR body's "Considered, not filed" table; re-evaluate
  if it appears in a CI failure.
