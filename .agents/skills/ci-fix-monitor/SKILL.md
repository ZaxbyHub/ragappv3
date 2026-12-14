---
name: ci-fix-monitor
description: >
  Monitor and fix CI on an open RAGAPPv3 pull request until every required check
  is green. Load when asked to watch CI, diagnose red checks, or drive a PR to
  passing. Covers job triage, diagnose-before-fix, and re-push or rebase.
---

# CI Fix & Monitor Protocol (RAGAPPv3)

Activates when the user asks to monitor CI, fix CI failures, or resolve red
checks on a PR in this repository.

For the commit/push/rebase/force-with-lease mechanics themselves, defer to
**`.claude/skills/commit-pr/SKILL.md`** — this skill is about *diagnosing and
fixing* the failures, not re-deriving publication rules. To reproduce a gate
locally before re-pushing, use `ci-compatibility-audit`.

## The CI surface (what can go red)

The PR workflow is `.github/workflows/ci.yml`. Use the check rollup to find
the failing job and `ci-compatibility-audit` for its current commands, including
the separate Playwright jobs and conditional native, Windows, runbook and
Docker checks. Confirm that any path-filtered skip is expected for the diff.

| Job | Steps that can fail | Run locally from |
|-----|--------------------|------------------|
| **Frontend** | Toolchain install and contract checks, typecheck, lint, API and accessibility smoke, Vitest, coverage, root and subpath builds | `frontend/` |
| **Backend** | Lockfile checks and install, `ruff check .`, `pytest --tb=short -v --timeout=300 --timeout-method=thread -rs -n auto --cov --cov-report=term-missing tests/` under the CI watchdog, then the watchdog canary | `backend/` |
| **Quality contracts** | Quality contracts commands in the `Local Mirror Commands` section of `ci-compatibility-audit` | repo root |
| **SAST (bandit)** | `python scripts/run_bandit.py` compares findings against the committed baseline | repo root |

The Backend job runs `tests/` with xdist and enforces coverage in the same
pytest invocation. The Test step uses `ci_backend_watchdog.py` with a 50-minute
step ceiling. A silent wedge can emit `WATCHDOG-FIRED` and exit 88. See the
failure-specific triage below.

## Tool availability

Use the `gh` CLI when available; otherwise use the GitHub MCP tools. Verify MCP
tool availability with `ToolSearch` before the first call in a session.

| `gh` CLI | GitHub MCP equivalent |
|---|---|
| `gh pr checks <number>` | `mcp__github__pull_request_read` method `get_check_runs` |
| `gh run view <run-id> --job <job-id> --log` | `mcp__github__get_job_logs` (`job_id`, `return_content: true`) |
| `gh pr view <n> --json mergeable` | `mcp__github__pull_request_read` method `get` |
| `gh pr edit --title` | `mcp__github__update_pull_request` (`title`) |

## Step 1 — Fetch current status

Read the complete check rollup on the exact PR head, including separate
Playwright jobs and path-filtered jobs. Use the latest result when a run
supersedes another run for the same check and head. Apply Step 7 before
reporting success. Record all failures and unexplained skips.

## Step 2 — Get the real error before fixing anything

Diagnose-before-fix is mandatory. For each failed job, fetch the **tail** of the
log (last ~100 lines unless the error is near the start) and find the exact
marker:

- **Backend → ruff**: a rule code + location, e.g. `F841`, `E501`, `F541`
  (`<file>.py:<line>: <code>`). Fix the cited line.
- **Backend → pytest**: a Python traceback ending in `assert X == Y` (the diff
  tells you expected vs actual) or an error like `database is locked` /
  `Incorrect number of bindings`. Note the `<file>.py::<Class>::<test>`.
  - For pytest-timeout failures: look for `TimeoutExpired` and the test name.
  - Since #1021 the suite runs `--timeout-method=thread`: an in-suite hang
    aborts the wedged worker within the per-test timeout and the output
    names the hung node — `worker 'gwN' crashed while running '<nodeid>'`
    (xdist replaces the worker and the suite keeps running; the RUN goes
    red at end-of-suite with the crashed node named). The worker's stack
    dump does not surface through xdist — re-run that nodeid standalone
    with `--timeout-method=thread --timeout=30` to get the Timeout banner +
    all-thread stack dump. A slow-but-completing test over 300s also shows
    as a crashed worker. Disclosed residual: a native call that holds the
    GIL indefinitely starves both timeout methods — that subclass is now
    BOUNDED by the #1021 out-of-process watchdog (see the C-level hang
    triage row below); audit it as the pre-#1021 C-level case
    (bcrypt hashpw, sqlite3.connect, fcntl locks) via the last PASSED test.
- **Frontend → typecheck/build**: `error TS####` with file + line. `npm run
  build` runs `tsc` first, so a type error fails the build too.
- **Frontend → lint**: an eslint warning line — CI uses `--max-warnings 0`, so a
  *warning* is a failure. Fix it; do not bump the threshold.
- **Frontend → test**: `FAIL src/...test.tsx` + the failing assertion.
- **Quality contracts**: the script prints the specific contract or scope-drift
  violation and exits non-zero — read that message; it names the surfaces that
  disagree.

Do not guess the cause from the job name. Read the log.

## Step 3 — Classify the failure

| Class | How to tell | Action |
|---|---|---|
| **Introduced by this PR** | Failure references a file/area your branch touched | Fix it before merge |
| **Also present on `master`** | The same failure reproduces on `master`, unrelated to this diff | Do not silently defer it: fix it if in scope, or record the evidence and route a concrete follow-up per `CONTRIBUTING.md`'s follow-up issue guidance. |
| **Environment / branch drift** | `npm ci` lockfile mismatch, or `check_pr_scope_drift.py` empty diff because base history isn't fetched | Re-sync (rebase onto `master`, refetch `origin/master`) |
| **C-level hang (GIL-held, silent)** | pytest -v produces zero output for 30+ min, no TimeoutExpired, and the #1021 thread-method crashed-worker signature is ABSENT | GIL-held native hang (bcrypt, sqlite3, fcntl) — the residual class both timeout methods cannot fire on. The #1021 watchdog now bounds it: look for the `WATCHDOG-FIRED` banner (names every pending test), per-PID stack dumps (py-spy, else the SIGUSR2 faulthandler files), and step exit 88 at ≤~47m — the dump settles the attribution on the recurrence. Re-run clears nothing: read the captured stacks. |

Confirm "pre-existing" by reproducing on `master` in a throwaway worktree (see
`running-tests` → *Confirming a pre-existing failure*) before claiming it.
**Check your own session history first** — a test you edited earlier this
session is not pre-existing.

## Step 4 — Fix, by job

Reproduce locally first (commands above / `ci-compatibility-audit`), apply the
minimal fix, then re-verify locally before pushing.

### Backend (ruff)
```bash
cd backend && ruff check .          # reproduce
ruff check --fix .                  # auto-fixable rules (F841, whitespace, …)
# fix the rest by hand, then:
ruff check .
```

### Backend (pytest)

For PR-introduced test failures, reproduce in isolation:
```bash
cd backend && pytest --tb=short -v tests/<file>.py::<Class>::<test>
```

For full-suite reproduction (mimics CI, the canonical invocation #1038 pins):
```bash
cd backend && pytest --tb=short -v --timeout=300 --timeout-method=thread -rs -n auto --cov --cov-report=term-missing tests/
# Use a focused selector for the first diagnostic pass.
```

#### Common Backend test failure patterns (from PR #215 diagnostic history)

1. **Missing dependency override**: Test setUp only overrides `get_current_active_user` but the endpoint uses `Depends(get_evaluate_policy)` or `Depends(get_db)`. FastAPI resolves all dependencies even if not called → real DB connection acquired → pool hang. **Fix**: add the missing override in setUp, matching what the endpoint actually needs.

2. **Singleton connection pool pollution**: `_pool_cache` in `app/models/database.py` persists across the full test run. The conftest.py `pytest_configure` only deletes `app.*` modules at startup, not between tests. **Fix**: add an autouse fixture in `tests/conftest.py` that closes all pools in `_pool_cache` and clears the cache both before AND after yield. Pattern in `tests/conftest.py::_reset_db_pool`.

3. **Cumulative bcrypt slowness**: bcrypt cost factor 14 = ~1 sec per hash. If a test creates 50+ users in a loop, setUp is 38 sec; multiple test classes → cumulative 5+ min. **Fix**: session-scoped autouse fixture in conftest.py that pre-computes the bcrypt hash for common test passwords ('pass123') once at session start. CRITICAL: patch `pwd_context.hash` (the underlying CryptContext method), NOT `hash_password` (the wrapper). Test modules that do `from app.services.auth_service import hash_password` capture the reference at import time, bypassing module-level patches. See `tests/conftest.py::_cache_bcrypt_hash_for_test_passwords`.

4. **Test passes for the wrong reason**: a test that inspects `call_args[0][0]` (positional) when the production code calls with kwargs may pass by inspecting the LAST call (which is from a different code path). **Fix**: use `call_args_list` and find the right call by signature. Always verify WHICH call the test inspects.

5. **Bounded queue with no consumer (deadlock)**: When adding `asyncio.Queue(maxsize=N)` for DoS mitigation, audit all `put()` call sites. If `put()` happens BEFORE any consumer task is spawned, deadlock on >N items. **Fix**: spawn consumers before producers. Pattern in `BackgroundProcessor.start()`.

#### When the suite is too slow for the 50m step timeout

If the full suite approaches the Test step deadline, check for:
- A test in a tight loop calling a slow function (e.g., bcrypt) — see pattern 3 above
- A transient hosted-runner slowdown. Compare recent run durations; consider a same-head rerun only when the failure signature is not a repeated deterministic failure. Follow the [rerun classification protocol](../ci-compatibility-audit/SKILL.md#classification-protocol-runs-before-the-rerun-decision).

## Step 5 — Branch drift / rebase

If the failure is branch drift (base moved, lockfile or contract changed on
`master`):
```bash
git fetch origin master
git rebase origin/master
# if the rebase conflicts, abort and escalate — do not force a resolution:
#   git rebase --abort
git push --force-with-lease origin <branch>
```
`--force-with-lease` is required after a rebase and refuses to clobber remote
commits that appeared after your last fetch. Never plain `--force` a shared
branch.

## Step 6 — Push and re-monitor

Push once via the `commit-pr` flow, then wait for the **next** CI result before
pushing again — do not stack pushes on un-confirmed CI. If checks stall in
`queued`, re-fetch status manually and report the stall rather than waiting
indefinitely.

**CI may not trigger after force-pushes.** If no new check-run appears within
2 minutes of a force-push, rebase onto latest `origin/master` first — this
triggers a fresh `pull_request synchronize` event more reliably than close/
reopen cycles or empty-commit pushes.

For multi-iteration CI fix runs: keep each fix commit SMALL and focused.
A single-line test update or single-config change is better than a
multi-file refactor when the goal is to bisect which fix worked. Reviewers
read each commit; giant commits hide intent.

## Step 7 — Verify all green

Confirm the required checks and every applicable CI workflow job on the
current PR head. Record expected skips for conditional jobs when the path
filter explains them. Investigate any failure, pending check, or unexplained
skip before reporting that CI is green.

## Anti-patterns

- Do NOT watch CI passively without reading the failing log first.
- Do NOT call a failure "pre-existing" without reproducing it on `master`.
- Do NOT silence `check_pr_scope_drift.py` by editing unrelated files — fix the
  real drift.
- Do NOT raise the eslint `--max-warnings` threshold to dodge a warning.
- Do NOT look for dist-check, biome, bun, or a per-OS test matrix — this repo
  has none of them. (The Native lock install job runs on Windows and macOS,
  but it runs no tests: per lock it installs into a fresh venv with
  `--require-hashes` and runs `pip check`, then a native `lancedb`/`pyarrow`
  table round-trip in both venvs and `scripts/p05_wheel_sources.py`, which
  fails if any package installed from an sdist other than `langdetect`;
  issue #801.)
- Do NOT stack pushes on un-confirmed CI. Wait for the next result.
- Do NOT make speculative fixes without reading the log — pytest-timeout
  doesn't fire on C-level hangs; the actual hang may be a different mechanism
  than your hypothesis suggests.
- Do NOT add multi-file refactors in CI fix commits — keep each fix focused
  to make the intent reviewable.
- After a rebase, a `--force-with-lease` push is expected; a plain push will be
  rejected.
