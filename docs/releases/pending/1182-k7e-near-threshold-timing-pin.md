# K7 timing evidence: the 8-row near-threshold adversarial worst case is pinned (#1182)

Issue: #1182 (workstream J, PR 7 of 8; closes #1006 AC4 residual — "the 8-row
worst case (measured 11–26 s by reviewer probes at adversarial density) is
the load-bearing number in `fts_query.py`'s threshold rationale and is
currently pinned by nothing").

## What changed

- New K7 acceptance file
  `backend/tests/test_k7e_near_threshold_rows.py` (the k7e suite already cited
  by `backend/tests/test_k7_snippet_guard_census.py` and the #1002 release
  fragment — that forward reference now resolves):
  - **Fixture (near-threshold, full size):** 10 KMS entries — the 8-row KMS
    retrieval candidate cap (`backend/app/services/kms_retrieval.py`
    `_FTS_LIMIT`) plus two overflow rows — whose bodies are adversarial-density
    text (every token matches one of the `opmed cdp order` query prefix terms)
    sized to `FTS_SNIPPET_MAX_COLUMN_BYTES - 16` **bytes**, so the byte-length
    guard passes and `snippet()` really evaluates on every returned row. A
    self-check test fails if the fixture ever degenerates below 100 000 bytes
    or drifts away from the ceiling: a tiny fixture cannot prove the
    near-threshold claim.
  - **Candidates:** the FTS leg is asserted to match all 10 seeded rows (via
    the public `build_kms_fts_query`), and the composed
    `KMSRetrievalService.retrieve()` is asserted to return exactly the 8-row
    cap — the cap is saturated by near-threshold bodies and truncates the two
    extras.
  - **Actual plan:** every returned excerpt is asserted to come from the
    guarded `snippet()` leg (match-centered window, far under 600 chars)
    rather than the over-ceiling skip fallback (exactly the 600-char
    head window on an empty-summary fixture of this size).
  - **Measured work (the AC1 timing pin):** the composed query must complete
    within the documented worst-case budget — 26 s (the documented dev-box
    8 × 1.4–3.3 s figure in `backend/app/services/fts_query.py`) times an
    explicit 4× machine-speed allowance. Measured locally (sqlite 3.45.1, the
    probe version) before shipping: ~81 s on a loaded 1.8 GHz Xeon ≈ 3.1× the
    documented number, i.e. inside the allowance; the suite passes.
- No production code changed: this PR is evidence/coverage only. The frozen
  K7 files stay untouched.

## Why

The existing K7 timing checks all pin the guard's **skip** path (one
over-ceiling row, 5 s budget); the load-bearing multirow number that
justifies the 131072-byte ceiling — the 8-row adversarial-density worst case
disclosed in `backend/app/services/fts_query.py` and the #1002 release
fragment — had no executable pin. If the ceiling, the cap, or the snippet-cost
profile ever drifted, nothing failed. The number is now pinned empirically at
full sample size and distribution (8 snippet-bearing rows at adversarial
density, just under the shipped ceiling), with the two overflow rows proving
the candidate cap is what bounds the work.

## Migration steps

None — test-only change; no schema, config, API, or behavior change.

## Known caveats

- The timing assertion's budget is the documented 26 s dev-box worst case
  multiplied by an explicit 4× machine-speed allowance, because the
  documented figure is a dev-box wall-clock, not a CI-runner wall-clock
  (GitHub runners execute the suite under `-n auto` xdist contention; the
  local development host measured ~81 s ≈ 3.1×). The allowance is disclosed
  in the module docstring and the failure message. Regressions this pin
  exists for — snippet-cost blowups toward incident scale — sit ≥ 10× beyond
  the documented number and still trip; sub-200 000 ceiling drift is caught
  independently by the static envelope pin in
  `backend/tests/test_k7b_snippet_threshold_and_pins.py`.
- The 8-row cap is hard-coded in the test (documented rationale in the module
  docstring): the 11–26 s claim is an 8-row number, so a deliberate cap change
  must re-derive the pin rather than silently rescale it.
- The heavy leg takes tens of seconds (~30–90 s depending on host) — inside
  CI's 300 s per-test timeout and the 360 s watchdog quiet window, but it is
  the slowest K7 check; run it directly with
  `pytest tests/test_k7e_near_threshold_rows.py` when iterating.
