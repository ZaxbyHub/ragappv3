# RAGAPPv3 Testing Policy

Authoritative testing conventions and policy for this repository. Referenced by
the `writing-tests` skill in every agent tree and by `AGENTS.md`. Pairs with
`docs/engineering/conventions.md` and the `ci-compatibility-audit` skill.

---

## 1. Policy (what's expected)

- **New behavior ships with tests.** Features and bug fixes get corresponding tests in the same change. For a bug fix, add a test that reproduces the bug, then make it pass.
- **Assert behavior, not just status.** Backend: assert HTTP status **and** response body **and** the resulting DB state change. Frontend: assert the callback was invoked with the expected arguments / the expected DOM appeared — not merely that the component rendered.
- **Test the negative paths.** Cross-vault isolation, permission denials (403), invalid input (422), cascade deletes, and error branches. Security-sensitive paths often have an `*_adversarial` companion test file — follow that precedent.
- **Pool size and connection validation**: When adding configurable pool sizes or connection limits (e.g. `memory_store_pool_size`), add adversarial tests that verify validation rejects values below the minimum (e.g. 0, negative) and accepts values at or above the minimum.
- **No test theater.** A test whose name claims a behavior must actually exercise it. (Example fixed in this repo: a TagFilter test named "emits the tag id on selection" that never fired a selection — see `frontend/src/tests/documents-organization.test.tsx`.)
- **Match the production exception type** in mocks — don't catch/raise bare `Exception` when the code under test catches something specific.

---

## 2. Backend testing (pytest + unittest)

Config: `backend/pyproject.toml` `[tool.pytest.ini_options]` — `testpaths=["tests"]`, `python_classes=["Test*"]`, `python_functions=["test_*"]`, **`asyncio_mode = "auto"`** (async tests need no explicit marker). `backend/tests/conftest.py` sets test env vars (`USERS_ENABLED=false`, test JWT/admin secrets) and clears `app.*` modules before collection so settings re-init cleanly.

### Patterns
- Style is **`unittest.TestCase`** classes (and `unittest.IsolatedAsyncioTestCase` for fully-async cases), run under pytest. `setUp`/`tearDown` or `@pytest.fixture` are both used.
- **Route tests use a `SimpleConnectionPool` + FastAPI dependency overrides** (canonical example: `backend/tests/test_tags_routes.py`). The shape:
  - `tempfile.mkdtemp()` → `init_db(db_path)` → `run_migrations(db_path)`.
  - Override `get_db` (yield a pooled connection with `PRAGMA foreign_keys = ON`), `get_vector_store` (a `MagicMock` whose async methods are `AsyncMock`), `get_current_active_user` (a dict), and `csrf_protect`.
  - Always restore: `app.dependency_overrides.pop(...)` / `.clear()` and close the pool in teardown.
- Seed rows respecting FK order (insert the parent vault before child files). Verify cascades by deleting the parent and asserting child rows are gone (FKs are ON in the pool).
- Use `AsyncMock` for async service methods, `MagicMock` for sync, `unittest.mock.patch` for targeted internals (e.g. `WikiStore.mark_claims_stale_by_file`).
- **CSRF on mutating endpoints:** most state-mutating routes depend on `csrf_protect`. Route tests don't reconstruct the cookie/header double-submit — `conftest.py` auto-bypasses it via the pytest-only `RAGAPP_CSRF_TEST_BYPASS` env flag (honoured by `security.csrf_protect` **only** when `PYTEST_CURRENT_TEST` is also set, so it can't leak into production). Classification is automatic: a test **module whose source mentions "csrf"** is left to exercise the *real* validator; every other module is bypassed, which works for both the shared `app.main` app and tests that build their own `FastAPI()`. Filename alone is not used for classification. To test real CSRF enforcement, ensure the module source references csrf; to just call a protected endpoint, do nothing.
- **Per-file `unstructured` import stubs are load-bearing for CI**, not redundant boilerplate — CI installs the reduced `requirements-ci.txt` (see §4), which omits `unstructured` (and `sentence-transformers`). `lancedb` and `pyarrow` are now installed on CI for real (added for the issue-#513 acceptance checks under `tests/issue513_checks/`, which exercise the real LanceDB async surface), so their per-file stubs are local-machine fallbacks rather than CI requirements. Removing an `unstructured` stub can still break collection in CI even though the file passes locally with the full deps installed.

### Avoid the local event-loop trap
CI pins **Python 3.11**. On a newer local interpreter (e.g. 3.14), tests that call `asyncio.get_event_loop()` / `loop.run_until_complete(...)` fail with **`RuntimeError: There is no current event loop`** — this is a local-interpreter artifact, **not a regression**. Known-affected files include `test_embeddings_pooling_adversarial.py`, `test_exact_match_promote_adversarial.py`, `test_vault_query_limit.py`. Prefer `IsolatedAsyncioTestCase` / `asyncio.run(...)` over manual `get_event_loop()` in new tests; use a 3.11 venv locally when you can. The `ruff` lint gate and the CI-targeted tests are the reliable local signals.

### Active-user cache tests (`test_active_user_cache.py`)
Tests for `get_current_active_user` caching live in `backend/tests/test_active_user_cache.py`. Key patterns:
- **`SimpleConnectionPool` + `app.dependency_overrides`** harness (same as other route tests).
- Cache state is module-level in `deps.py` (`_ACTIVE_USER_CACHE` dict + `_ACTIVE_USER_CACHE_LOCK`). Tests must reset it in `setUp`/`tearDown` by calling `deps._ACTIVE_USER_CACHE.clear()` — patching `time.monotonic` to control TTL expiry is also necessary for expiry-edge cases.
- `invalidate_active_user_cache` is tested by inserting a cached entry, calling the function, and asserting the dict is empty.

### Vault permission query dispatch tests (`test_effective_vault_permissions_parallel.py`)
Tests for the `get_effective_vault_permissions` query dispatch live in `backend/tests/test_effective_vault_permissions_parallel.py`. Key patterns:
- Pins the post-#1206 contract: all four permission queries are wrapped in `asyncio.to_thread` but `asyncio.gather` is never part of the dispatch path (the concurrent gather form wedged on the caller's shared `sqlite3.Connection` under CI load — issue #1206).
- The `_SQLITE_SERIALIZED` flag in `authz_policy.py` now only gates the once-per-process `_warn_fallback_threading()` diagnostic for non-SERIALIZED builds; tests may monkey-patch `authz_policy._SQLITE_SERIALIZED` to force the warning path (patch the module attribute — `deps.py` imports only a copy of the value, so patching `deps` does not select the path). `backend/tests/test_d08_sequential_branch_parity.py` is the reference forcing test. The behavioral overlap pin and the AST source-shape census live in `backend/tests/test_authz_policy_query_isolation.py`.
- Seeds multiple vaults, groups, and memberships; asserts each vault returns the correct effective permission string.

### Auth override async-path tests (`test_auth_override_async_path.py`)
Tests for the `get_current_user_or_service_account` dependency-override branch (issue #312 / `authz-bridging-exceptions` skill) live in `backend/tests/test_auth_override_async_path.py`. Key patterns and policy:
- The override branch in `deps.py` (`get_current_user_or_service_account`) reads `app.dependency_overrides[get_current_active_user]` and must `await` the result only when it is a coroutine: `user = await _result if inspect.iscoroutine(_result) else _result`. The check must use `inspect.iscoroutine` — never `inspect.isawaitable` (the historical anti-pattern the `authz-bridging-exceptions` skill documents).
- The test overrides `get_current_active_user` with a **module-scope `async def`** (not a sync lambda) that calls another `async def`, matching AC-2 of the skill, then drives a real route (`GET /api/tags/documents/{id}`) through `TestClient`.
- **Two bug classes are guarded, and the distinction matters:** (1) *drop-the-await* is falsified **behaviorally** by a 200 (authorized) / 403 (denied) pair — mutating the branch to skip the await makes both fail because the raw coroutine reaches `_evaluate_policy`. (2) *`isawaitable`-vs-`iscoroutine`* is **not** behaviorally falsifiable here (the override is *called* before the check, so `_result` is a coroutine on which both predicates return True); it is pinned only by a **source-string tripwire** (`test_override_branch_uses_iscoroutine_not_isawaitable`). A purely behavioral falsifier for class 2 would require an `isawaitable` check on an uncalled `async def`, which does not exist in `deps.py`.
- `get_evaluate_policy` has no `dependency_overrides` read of its own; FastAPI resolves overrides of it directly. So a test overriding `get_evaluate_policy` with an `async def` would be vacuous — the override branch under test is on `get_current_active_user`.

---

## 3. Frontend testing (Vitest + React Testing Library + jsdom)

> This repo's frontend uses **Vitest**, not `bun:test`. If a generic skill mentions `bun:test`, that section does not apply here.

Config: `frontend/vite.config.ts` `test` block — `globals: true`, `environment: "jsdom"`, `setupFiles: ./src/test/setup.ts`. Test files are named `*.test.tsx`. `setup.ts` mocks `localStorage`, `window.confirm`, and `Element.prototype.scrollTo` (jsdom omits it).

### Browser-level e2e tier (Playwright, issue #573)

`frontend/e2e/` is a standalone Playwright package (own `package.json` +
lockfile; the root frontend package never installs Playwright). It drives the
**production build** — `npx vite preview --port 4173` with the API proxied to
a zero-dependency `node:http` stub backend on `:9090` (`stub-backend.mjs`,
which implements the real client contract: auth/CSRF/login/refresh/me,
vaults, sessions, durable-turn batch writes, and progressive SSE with
`SLOW`/`LENGTH` markers). CI runs it as the separate `e2e` job; locally:

```bash
cd frontend && npm ci && npm run build
cd e2e && npm ci && npx playwright install --with-deps chromium
# Smoke suite (always name the specs — a bare run absorbs the a11y matrix):
npx playwright test chat-smoke.spec.ts first-run-baseline.m01.spec.ts activity-tray.m04.spec.ts chat-width-budget.a07.spec.ts ui-layout.geometry.spec.ts command-palette-close.geometry.spec.ts
# A11y matrix (its own CI job; needs the frontend build above):
npx playwright test a11y-matrix.spec.ts a11y-rearm-865-868.spec.ts
```

The browser suite starts its own stub and waits for it to bind loopback.
If port 9090 is occupied, set `E2E_STUB_PORT` to a free port before
launching Playwright. The stub and preview proxy use the same override.
The smoke job runs `node stub-port-check.mjs` from `frontend/e2e` before
browser installation to check startup and port conflicts.

Write specs with resilient selectors (roles/aria-labels) and remember two
strict-mode facts that bit the first run: the inline citation chip and the
source-card list item share the accessible name `Source S1: <file>` (use
`.first()`), and a completed exchange also renders follow-up-suggestion
buttons whose text can embed the question (use `.first()` on question-text
locators after a reload).

### Established jsdom mock patterns
These cost real debugging cycles to discover — reuse them. Full worked examples and copy-paste snippets are in the `ci-compatibility-audit` skill's `references/frontend-testing-gotchas.md`.

1. **Router context** — components rendering `<Link>` / using `useNavigate`/`useParams` must be wrapped in `MemoryRouter`. Alias `render` to inject the wrapper file-wide.
2. **Radix `Select` (shadcn `ui/select`)** cannot be opened in jsdom (no pointer-capture). Either mock `@/components/ui/select` with a context that lets `SelectItem` clicks call `onValueChange` (when asserting selection wiring), or render-stub it (when you only need it present). Only module-mock it in files where the component under test is the sole `ui/select` consumer.
3. **Virtualized lists (`@tanstack/react-virtual`)** only render the visible window. Mock `useVirtualizer` to return all items so off-screen rows are assertable.
4. `vi.mock(path, factory)` is hoisted — the factory can't close over outer variables; `await import("react")` inside it.

Canonical examples: `frontend/src/tests/documents-organization.test.tsx`, `frontend/src/pages/DocumentsPage.test.tsx`, and the DocumentsPage virtualization suites.

---

### Feature gate / optional dependency removal checklist

When you remove or change a feature gate, optional dependency, or
install-presence check, scan all test files for assertions that codify the
old gate behavior:

- `grep -rl "<gate-symbol>" backend/tests/` — e.g. `ragas`, the feature-flag name
- `grep -rl "<endpoint-path>" backend/tests/` — e.g. `/eval/ragas`
- `grep -rl "<feature-flag-env>" backend/tests/` — e.g. `EVAL_ENABLED`

Update or remove tests that assert the removed gate; add tests that verify
the new behavior.

**Canonical anti-pattern:** `backend/tests/test_eval_feature_gate.py` asserted
`import ragas` behavior that was removed in issue #283.

---

## 4. What CI runs vs. what you should run

The CI workflow in `.github/workflows/ci.yml` runs the full test suite and the following platform and quality checks.

- **Frontend job:** the Frontend-toolchain contract nodes step (issue #742: the two issue-258 pytest nodes run here — their single CI venue — with a skip-fails guard), `npm run typecheck`, `npm run typecheck:contracts`, `npm run lint`, API smoke tests, the accessibility smoke (`npm run test:a11y`), full `npm test`, the coverage gate (`npm run test:coverage`), the toolchain-graph print (`node --version`, `npm --version`, `npm ls vite vitest @vitejs/plugin-react jsdom`, and the resolved `vite`/`vitest` versions — it fails the build when the two disagree), and three builds (production plus two subpath variants).
- **Playwright e2e smoke job:** the `frontend/e2e/` browser smoke suite (`chat-smoke.spec.ts`, `first-run-baseline.m01.spec.ts`, `activity-tray.m04.spec.ts`, `chat-width-budget.a07.spec.ts`, `ui-layout.geometry.spec.ts` — issue #1256 layout geometry, `command-palette-close.geometry.spec.ts` — issue #1254 palette close-button geometry) against the production build with a stub backend (issue #573). The step names its spec files explicitly so new specs never join it implicitly. Locally: `npx playwright test chat-smoke.spec.ts first-run-baseline.m01.spec.ts activity-tray.m04.spec.ts chat-width-budget.a07.spec.ts ui-layout.geometry.spec.ts command-palette-close.geometry.spec.ts` from `frontend/e2e` (a bare `npx playwright test` also runs the a11y matrix below).
- **Playwright a11y matrix job:** `frontend/e2e/a11y-matrix.spec.ts` (issue #778) — gate 1 (axe-core serious/critical-zero) runs every route x 320x568/640x360 x light/dark with a below-fold scroll-and-rescan pass; the interactive-offender probe (gate 2, WCAG 1.4.10 table-scoped exemption) and the outermost-main-landmark count (gate 4) run per route at 320x568 light only. Axe re-arm (#865-#868 closed): the full default rule set is enforced — no axe rule is waived, and `scripts/check_l07_a11y_gate_wired.py` fails CI if any `axe.run(` call in a gated spec carries options (rules/runOnly/exclude under any spelling), keeping the gate on the full default rule set. The same job also runs the focused re-arm probe suite `a11y-rearm-865-868.spec.ts` (wiki-card no-nesting, native list semantics, and the historical dangling-aria-controls probe; unnamed controls are guarded by the vitest census). The job's run step is wrapped in `timeout --kill-after=5s 492s` = 110% of its recorded pre-extension baseline (447s, job 139309699740) — the #871 AC8 job-time budget. Locally: `npx playwright test a11y-matrix.spec.ts a11y-rearm-865-868.spec.ts` from `frontend/e2e`.
- **Playwright a11y gate extensions job:** `frontend/e2e/a11y-focus-outline.spec.ts` (keyboard-focus outline measurement: computed width/style/colour against the ADJACENT surface, three themes, radio-proxy and composite controls) and `frontend/e2e/accessibility_gate_extensions.spec.ts` (issue #871: axe-version gate at load; seeded post-render violation detection with exact rule+element+route; synthetic-tree root discrimination via the allowlisted DOM-context call shape; interactive surfaces with a falsifiable below-fold control check). Its own bounded budget: `timeout --kill-after=5s 120s` (measured ~45-60s locally).
- **Quality contracts job:** all twenty-six contract scripts, in CI order: `scripts/check_runtime_contract.py`, `scripts/check_config_contract.py`, `scripts/check_double_hold_routes.py`, `scripts/check_g06_setup_docs.py`, `scripts/check_p01_email_docs.py`, `scripts/check_settings_consumers.py`, `scripts/check_g02_connection_result_type.py`, `scripts/check_batch_mock_seq.py`, `scripts/check_pr_scope_drift.py`, `scripts/check_sast_baseline.py`, `scripts/check_secretscan.py`, `scripts/check_test_collection_scope.py`, `scripts/check_a04_http500_detail_hygiene.py`, `scripts/check_b03_upload_migration_timeout.py`, `scripts/check_l05_raw_palette.py`, `scripts/check_l05_page_headers.py`, `scripts/check_l07_a11y_gate_wired.py`, `scripts/check_l09_skill_trigger_paths.py`, `scripts/check_l09_index_assets.py`, `scripts/check_l09_memory_response_fields.py`, `scripts/check_n05_draftclaim_nullable.py`, `scripts/check_p03_graceful_shutdown.py`, `scripts/check_p03_shutdown_envelope.py`, `scripts/check_p05_lock_wheel_digests.py`, `scripts/check_p05_ci_tool_pins.py`, `scripts/check_p05_install_recipes.py` (mirrored by the `justfile` `quality-contracts` recipe).
- **CPU operator runbook smoke job:** runs `scripts/runbook_smoke.sh` with the shipped CPU Compose override, local model stub, and disposable data to exercise the documented operator flows.
- **Installation guide check** — Backend pytest exercises `scripts/check_installation_doc.py`. Changes to the checker also trigger CPU operator runbook smoke.
- **Detect docker scope job:** a paths-filter that arms the docker smoke, native lock install, operator runbook, and Windows grouped stop jobs when their inputs change.
- **Windows grouped stop smoke job:** runs on `windows-latest` when a shipped launcher or stop script, the smoke harness or contract test, or the CI workflow changes. It verifies grouped CTRL_BREAK delivery and graceful exit using an isolated listener and the shipped wrapper, sender, and stop script.
- **Docker build smoke job:** builds the root and frontend images (no push) when the docker surface changed, proving a green run ships a buildable image.
- **Native lock install job:** (issue #801) a `windows-latest` + `macos-latest` matrix, armed by the Detect docker scope job's `native_lock` paths filter (`backend/requirements*.txt`, `scripts/update-lock.sh`, `scripts/update-lock.ps1`, `scripts/p05_wheel_sources.py`, `.github/workflows/ci.yml`). It installs each documented lock (`backend/requirements-lock-ci.txt`, `backend/requirements-lock.txt`) in its own fresh Python 3.11 venv with `pip install --require-hashes`, then runs `pip check`, a native `lancedb`/`pyarrow` smoke (connect, create a table, count its rows) in both venvs, and fails if any package installed from an sdist other than the pure-Python, wheel-less `langdetect` (`scripts/p05_wheel_sources.py`). It runs no tests; see `docs/engineering/lockfiles.md`.
- **SAST (bandit) job:** `scripts/run_bandit.py` — fails on new bandit findings or unused `# nosec` suppressions against the committed baseline.
- **Backend job:** uv universal-lockfile byte-diff verification plus the live-PyPI publisher-digest comparison (`python scripts/check_p05_lock_wheel_digests.py --online`, #801), hash-pinned install (`requirements-lock-ci.txt` with `--require-hashes`), `ruff check .`, and the full pytest suite (`pytest --tb=short -v --timeout=300 --timeout-method=thread -rs -n auto --cov --cov-report=term-missing tests/` under a step-level `timeout-minutes: 50` (#742) with the #566 TypeScript parser installed outside the repo tree via `NODE_PATH`; the thread method covers both demonstrated hang classes — the old signal method cannot fire during a GIL-releasing C-block call, while it DOES interrupt starved-pool joins; a GIL-held hang starves both methods and is the disclosed residual class, #1021). The residual recurred post-closure (master run 43515466761, merge commit 08a2e511, 2026-11-13: the Test step reached 99% with zero FAILED lines before the step timeout killed it, and the four-leg canary PASSED on that same attempt — the canary proves the timeout wiring but could not detect or prevent the residual hang; the production trigger remains UNDIAGNOSED: a GIL-held native call or another mechanism). Since #1021's reopening the run is wrapped in the out-of-process watchdog `scripts/ci_backend_watchdog.py` (`python ../scripts/ci_backend_watchdog.py --quiet-window 360 --poll-interval 5 --hard-deadline 2700 -- <canonical pytest invocation>`): it bounds the residual class from outside — 360s of output silence (the 300s per-test timeout plus a 60s grace, so the in-process timeout always fires first when it can) or the 45-minute hard deadline fires a `WATCHDOG-FIRED` banner naming every pending test, captures per-PID stacks (opportunistic py-spy; primarily the SIGUSR2 faulthandler hook loaded via `PYTHONPATH` sitecustomize — a C-level dump that needs no GIL and writes to files pytest/xdist capture cannot swallow; per-PID provider failures are disclosed in the banner), kills the process group, and fails the step with exit 88 — exiting by ~47m05s worst case (2700s + ≤5s poll + ≤120s bounded FIRE, 175s inside the 50-minute ceiling). The captured stacks settle the trigger's attribution on the next recurrence.

The historical Draft Room capability contract guards (`scripts/check_l02_capability_fixture_keys.py`
and `scripts/check_l02_capability_reader_keys.py`) remain owned by
`backend/tests/test_l02_ci_guards.py`. The strengthened feedback guards
(`scripts/check_l02_capability_fixture_keys_feedback.py` and
`scripts/check_l02_capability_reader_keys_feedback.py`) are owned by
`backend/tests/test_l02_ci_guards_feedback.py`. Both test modules run through
the Backend job's full pytest suite; they are not Quality-contracts checks and
do not require a second TypeScript installation in that job.

Four more workflows complete the gate lattice: `closure-evidence.yml` (PRs whose bodies close an issue must name verifiable closure evidence; warn-mode rollout per issue #568), `nightly.yml` (full-dependency suite with real parsers + the parser bake-off), `nightly-quality-gates.yml` (the mutmut backend mutation floor, schemathesis OpenAPI contract fuzzing, and StrykerJS frontend mutation), and `gate-liveness.yml` (daily scheduled-workflow liveness check — fails naming any scheduled tier without a successful scheduled run in 48h; added by issue #739). An inventory of this lattice that names fewer jobs or scripts than `.github/workflows/ci.yml` actually defines is a contract violation — `scripts/check_runtime_contract.py` enforces the job/script inventory of this section and of `docs/engineering/conventions.md` against the workflow (issue #655).

> **Windows/Git Bash caveat for the subpath build:** Git Bash's MSYS layer
> rewrites leading-slash environment values into Windows paths, so
> `VITE_APP_BASENAME=/knowledgevault npm run build` fails with
> `Base path contains unsafe characters: "C:/Program Files/Git/knowledgevault"`
> (the error names the received value since issue #567). Prefix the command
> with `MSYS_NO_PATHCONV=1`, or run it from PowerShell — on Linux/CI the
> command needs nothing special.

> **Windows host test baseline (pre-existing, not regressions):** a full
> test-suite run (backend or frontend) on a Windows/CRLF checkout reports a
> stable set of environmental failures that CI (Linux) never sees. The stable
> backend set is 44 failing ids. Know them before debugging: (1) 41 items in
> `tests/draft_room/test_gold_corpus_contract.py` — the gold-corpus manifest
> pins sha256 hashes of LF fixture bytes, and a CRLF checkout rewrites them
> (provable in seconds with `git show HEAD:<fixture> | sha256sum` vs the
> on-disk hash; the issue-#658 `retrieval_gold` corpus deliberately hashes
> CRLF-normalized bytes and is NOT part of this failure class); (2)
> `test_check_test_collection_scope.py::test_git_command_failure_outside_repo_falls_back`
> — the degraded-mode fallback shells out to `git`, which the local MSYS
> environment resolves differently than CI's; (3)
> `test_draft_input_storage.py::TestPathSafety::test_symlink_escape_rejected`
> — Windows symlink privilege (WinError 1314); (4)
> `test_upload_validation_regression.py::TestSecureFilename::test_strips_traversal`
> — POSIX-only backslash-traversal semantics; (5) occasional timing flakes
> under `-n auto` load (e.g. `test_org_invites` concurrent-accept — passes in
> isolation; on a full-suite DRIFT confined to this flake class, re-run the
> drifted ids in isolation before concluding regression). (6) Frontend: under full-suite load on Windows the full-App render specs (`src/App.subpath.test.tsx`, `src/App.draft-room.test.tsx`) can exceed Vitest's default 5000ms timeout —
> they carry an explicit per-suite budget and pass in isolation; treat a timeout in only these specs as this known load-sensitive class; anything
> else is a regression. (7) Backend: a Windows run can exit 1 after all tests pass with `PermissionError [WinError 5]` on
> `pytest-of-<user>\pytest-current` during teardown — zero FAILED lines, no summary; re-run with `--basetemp` inside the repo (e.g.
> `--basetemp=.swarm/pytest-tmp`) to get a clean result. Anything outside this set deserves investigation.

**The backend CI dependency set is reduced — "locally green" ≠ "CI green".** CI installs only `requirements-ci.txt` + `requirements-dev.txt`, which omit `unstructured` and `sentence-transformers` (stubbed per-file at test time); `lancedb` and `pyarrow` are installed for real — they were added to `requirements-ci.txt` so the issue-#513 acceptance checks (`tests/issue513_checks/`) can exercise the real LanceDB surface instead of the stub. A dev machine usually has the full `requirements.txt`, so a backend test can pass locally yet fail in CI at import (`ModuleNotFoundError`). To validate a backend **test-scope** change (e.g. adding a file to the CI pytest list) faithfully — and faster, with no multi-GB model/db loads — reproduce the CI env instead of trusting the local run:

```bash
python -m venv /tmp/civenv
/tmp/civenv/bin/pip install -r backend/requirements-ci.txt -r backend/requirements-dev.txt
cd backend && /tmp/civenv/bin/python -m pytest -q tests/<candidate_file>.py
```
