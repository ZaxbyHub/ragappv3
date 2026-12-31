# RAGAPPv3 Engineering Conventions

Authoritative engineering conventions for this repository. This is the source
of truth referenced by the `engineering-conventions` skill in every agent tree
(`.claude/`, `.agents/`, `.opencode/`) and by `AGENTS.md`.

Conventions here are **descriptive of what the codebase actually does** — match
the existing pattern in the file you are editing over anything written here, and
update this doc when a convention genuinely changes.

---

## 1. Stack & top-level layout

- **Backend** — Python 3.11, FastAPI + SQLite + LanceDB, under `backend/`.
- **Frontend** — React + TypeScript + Vite, Vitest, shadcn/ui + Tailwind, under `frontend/`.
- **Contract scripts** — `scripts/check_runtime_contract.py`, `scripts/check_config_contract.py`, `scripts/check_double_hold_routes.py`, `scripts/check_g06_setup_docs.py`, `scripts/check_p01_email_docs.py`, `scripts/check_settings_consumers.py`, `scripts/check_g02_connection_result_type.py`, `scripts/check_batch_mock_seq.py`, `scripts/check_pr_scope_drift.py`, `scripts/check_sast_baseline.py`, `scripts/check_secretscan.py`, `scripts/check_test_collection_scope.py`, `scripts/check_a04_http500_detail_hygiene.py`, `scripts/check_b03_upload_migration_timeout.py`, `scripts/check_l05_raw_palette.py`, `scripts/check_l05_page_headers.py`, `scripts/check_l07_a11y_gate_wired.py`, `scripts/check_l09_skill_trigger_paths.py`, `scripts/check_l09_index_assets.py`, `scripts/check_l09_memory_response_fields.py`, `scripts/check_n05_draftclaim_nullable.py`, `scripts/check_p03_graceful_shutdown.py`, `scripts/check_p03_shutdown_envelope.py`, `scripts/check_p05_lock_wheel_digests.py`, `scripts/check_p05_ci_tool_pins.py`, `scripts/check_p05_install_recipes.py` (all twenty-six run in CI; the inventory is enforced against `ci.yml`).
- **Installation guide check** — Backend pytest exercises `scripts/check_installation_doc.py`. Changes to the checker also trigger CPU operator runbook smoke.
- **CI** — `.github/workflows/ci.yml` (jobs: Frontend, Playwright e2e smoke, Playwright a11y matrix, Playwright a11y gate extensions, Quality contracts, CPU operator runbook smoke, Detect docker scope, Docker build smoke, Native lock install, Windows grouped stop smoke, SAST (bandit), Backend). See `docs/engineering/testing.md` and the `ci-compatibility-audit` skill.
- **User-facing docs** — `docs/` (admin-guide, email-ingestion, release, etc.). Engineering docs live under `docs/engineering/`.

---

## 2. Backend conventions (`backend/app/`)

### Directory layout
| Path | Holds |
|---|---|
| `app/main.py` | App init, router registration (`include_router(..., prefix="/api")`), middleware, exception handlers |
| `app/api/routes/` | One module per domain; each exports `router = APIRouter()` |
| `app/api/deps.py` | Dependency-injection functions: `get_db`, `get_vector_store`, `get_current_active_user`, `get_evaluate_policy`, `require_*`, `UserRole` |
| `app/services/` | Business-logic classes (TagStore, WikiStore, VectorStore, EmbeddingService, …) |
| `app/models/database.py` | `SCHEMA` constant, `SQLiteConnectionPool`, `init_db`, `run_migrations`, `migrate_*` functions |
| `app/config.py` | Pydantic `Settings` (env-var backed); singleton `settings` |
| `app/migrations/` | Standalone migration scripts invoked from lifespan |
| `app/middleware/`, `app/utils/`, `app/security/`, `app/lifespan.py` | Cross-cutting concerns |

### Routes
- Define `router = APIRouter()` per module; register in `app/main.py` with `app.include_router(router, prefix="/api")`.
- Inject everything via FastAPI `Depends(...)`: connection (`get_db`), services (`get_vector_store`), current user (`get_current_active_user`), policy (`get_evaluate_policy`).
- Request/response shapes are **Pydantic `BaseModel`** classes. Use `ConfigDict(from_attributes=True)` when serializing DB rows; use `@field_validator(..., mode="before")` for normalization.
- Errors: `raise HTTPException(status_code=..., detail="lowercase message")`. No error codes in the body.
- **Route ordering matters**: register specific/static paths (e.g. `GET /documents/stats`) before dynamic `GET /documents/{file_id}` so the int path param doesn't shadow them.
- Rate limiting via `slowapi` (`@limiter.limit("30/minute")`); CSRF via `csrf_protect` dependency on mutations.

### Database
- All connections come from `SQLiteConnectionPool` (`get_pool(path)`, cached per path). WAL mode, `busy_timeout=30000`, and **`PRAGMA foreign_keys = ON`** are set on every connection — rely on FK `ON DELETE CASCADE` rather than manual cleanup.
- Schema lives in the `SCHEMA` constant in `app/models/database.py`. Tables/indexes use `CREATE TABLE/INDEX IF NOT EXISTS`. FTS5 virtual tables (`*_fts`) have auto-sync triggers.
- **Migrations** are idempotent functions taking `(sqlite_path)`: open conn → check existence (`PRAGMA table_info`/`sqlite_master`) → apply if needed → commit. DDL migrations are named `migrate_add_*`; data-rewrite migrations use a descriptive verb (`migrate_sanitize_*`, `migrate_redact_*`, `migrate_widen_*`) and should journal start/succeeded outcomes via `record_migration_outcome` when operators must be able to prove they ran. Register every new migration in `run_migrations`.
- Multi-statement atomic writes use an explicit transaction (`BEGIN IMMEDIATE` … `commit()`/`rollback()`). Before starting one, clear any dangling implicit transaction (`if conn.in_transaction: conn.rollback()`) — a prior best-effort call may have left one open. Backstop: `SQLiteConnectionPool.release_connection` rolls back any transaction a handler leaves open at release (issue #548) and logs `WARNING pool_release_rollback` — if you see that event, fix the leaking call site rather than relying on the pool.

### Services
- Service classes take a `db: sqlite3.Connection` (SQLite-backed, e.g. `TagStore(conn)`) or a `db_path: Path` (LanceDB-backed, e.g. `VectorStore`).
- Return rows as `@dataclass` records (e.g. `MemoryRecord`); convert to dicts at the API boundary with `dataclasses.asdict`.
- Scope every query that joins user data by vault. Defense-in-depth: join to `files` and require `tag.vault_id = file.vault_id` rather than trusting upstream checks alone.
- **`MemoryStore` has a dedicated connection pool**: `MemoryStore` creates its own `SQLiteConnectionPool` sized by `settings.memory_store_pool_size` (default 10, minimum 5). This pool is independent of the main app pool and is used for concurrent memory retrieval operations.

### Async
- FastAPI handlers are `async`; SQLite is sync. Wrap blocking DB work in `await asyncio.to_thread(...)`. LanceDB/embedding services are natively async.

### RBAC / vault scoping
- `UserRole`: VIEWER(1) < MEMBER(2) < ADMIN(3) < SUPERADMIN(4). Vault permission levels: read(1) < write(2) < admin(3).
- Authorize through `evaluate = Depends(get_evaluate_policy)` then `await evaluate(user, "vault", vault_id, "read"|"write"|"admin")`. Resolution order: superadmin → app-admin baseline → explicit `vault_members` → `vault_group_access` via group membership (asserted only while the user is a member of the group's organization — org removal always revokes derived group memberships and their vault grants) → `visibility` (public/org). Org-less vaults (`org_id` NULL) are global and accept groups from any organization (pinned policy, issue #721).
- Use `require_vault_permission(...)` / `require_admin_role` / the "admin somewhere" pattern (`require_document_admin`) for endpoint gates. Dependencies resolve before body validation, so an unauthorized caller gets 403 even on a malformed body.
- **`require_vault_permission` uses DI-injected db**: Unlike the legacy `evaluate_policy()` standalone that opens its own pool connection, `require_vault_permission` passes the injected `db` connection to `get_evaluate_policy(db)`, avoiding a second pool connection per vault-protected request.
- **`get_effective_vault_permissions` sequential query dispatch (issue #1206)**: The four permission sub-queries (`vault_members`, `vault_group_access`, public vaults, org vaults) all execute on the caller's single `sqlite3.Connection` and therefore run strictly one at a time via sequential `asyncio.to_thread` calls — never through `asyncio.gather(asyncio.to_thread(...))`, whose concurrent threads on the shared connection wedged inside `db.execute` under full-suite CI load (Backend exit 88, watchdog quiet arm, no failing test). A module-level `authz_policy._SQLITE_SERIALIZED` flag survives only to gate a once-per-process `_warn_fallback_threading()` diagnostic on non-SERIALIZED builds; tests may still monkey-patch `authz_policy._SQLITE_SERIALIZED` to force the warning path (`backend/tests/test_d08_sequential_branch_parity.py` is the reference). The no-concurrent-dispatch contract is pinned behaviorally (overlapping-execute recorder) and structurally (AST census) in `backend/tests/test_authz_policy_query_isolation.py`.

### Active-user cache (`get_current_active_user`)
- `get_current_active_user` caches user-row lookups in a process-local `dict` (`_ACTIVE_USER_CACHE`) keyed by `user_id`, with a configurable TTL via `settings.active_user_cache_ttl_seconds` (default 30 s, range 5–300 s).
- Cache validity is checked with `time.monotonic()` so clock adjustments do not extend or shorten lifetimes unexpectedly.
- Cache is thread-safe: `_ACTIVE_USER_CACHE_LOCK` (`threading.Lock`) guards all reads and writes.
- **Cache invalidation**: `invalidate_active_user_cache(user_id)` removes the cached entry. All user-mutation endpoints (`update_me`, `change_password`, `update_user`, `admin_reset_password`, `update_user_role`, `update_user_active`, `delete_user`) call this after successful writes so the next `get_current_active_user` call fetches fresh data. Every mutation to `user_sessions` must also invalidate the user's cache after commit, so cached session IDs cannot delay access-token revocation or reject a newly issued session-bound token.
- **Single-worker scope (issue #1447)**: `_ACTIVE_USER_CACHE` is process-local, so a multi-worker deployment (`uvicorn --workers N`, N>1) can serve a stale session set from a worker that has not yet invalidated its copy, delaying cross-device revocation by up to the TTL. The shipped image pins `--workers 1` (`Dockerfile`), so immediate revocation is guaranteed only in single-worker mode; scaling out workers requires a shared invalidation channel (tracked separately). Refresh-token rotation keeps the session row id stable (UPDATE in place), so rotating in one tab does not invalidate sibling tabs' access tokens.

### Config, logging, naming
- Config via `app/config.py` `Settings` (UPPER_SNAKE env vars → snake_case attrs); `SecretStr` for secrets; insecure defaults rejected at startup. Keep `.env.example` in sync (the `config-env-contract-check` skill audits this).
- Per-module `logger = logging.getLogger(__name__)`; structured request logging with field scrubbing in middleware.
- snake_case for modules/functions/tables/routes, PascalCase for classes, `_private` prefix for internals, `*Error` for exceptions.

---

## 3. Frontend conventions (`frontend/src/`)

### Directory layout
| Path | Holds |
|---|---|
| `pages/` | Route-level page components, lazy-loaded in `App.tsx` |
| `components/<feature>/` | Feature components + their local hooks (e.g. `components/documents/useDocumentPolling.ts`) |
| `components/ui/` | shadcn/ui primitives |
| `components/shared/` | Reusable cross-feature components (StatusBadge, EmptyState) |
| `lib/` | `api/` (per-domain axios modules), `utils.ts` (`cn()`), `formatters.ts`, `fileIcon.tsx`, `paths.ts` |
| `stores/` | Zustand stores (`useAuthStore`, `useVaultStore`, `useUploadStore`, …) |
| `hooks/` | Cross-feature custom hooks |

### API client (`lib/api/`)
The HTTP client is split into per-domain modules under `lib/api/`:
- `lib/api/index.ts` — barrel re-export (`export * from "./tags"`, etc.); `export default` from `core`
- `lib/api/core.ts` — axios client, interceptors (JWT/CSRF), shared types, utility functions, and document CRUD operations
- `lib/api/tags.ts` — tag CRUD
- `lib/api/folders.ts` — folder CRUD
- `lib/api/sessions.ts` — chat streaming, SSE parsing, session CRUD
- `lib/api/groups.ts` — group CRUD and member/vault management
- `lib/api/users.ts` — user listing and group assignments
- `lib/api/vault-groups.ts` — vault-group access management
- `lib/api/wiki.ts` — wiki page and knowledge compiler operations
- `lib/api/kms.ts` — knowledge management entry operations
- `lib/api/health.ts` — health check functions
- `lib/api/settings.ts` — server settings CRUD
- `lib/api/vaults.ts` — vault CRUD
- `lib/api/organizations.ts` — organization listing
- `lib/api/memories.ts` — memory CRUD
- `lib/api/auth-sessions.ts` — auth session management (list, revoke, change password)

The axios client (`apiClient`) is in `core.ts` with `baseURL = VITE_API_URL`. Bearer token attached via request interceptor (`setJwtAccessToken` from `useAuthStore`); CSRF token auto-attached to POST/PUT/PATCH/DELETE with 403 retry; 401 → silent refresh with backoff.

Prefer **options-object signatures** for functions with optional params (e.g. `listDocuments(options: ListDocumentsOptions)`), not long positional lists.

Export shared types/interfaces (`Document`, `Tag`, `Vault`, `ChatSession`, etc.) from `lib/api/core.ts` (re-exported from `index.ts`). **IDs from the API are typed as declared there** — `Document.id` is a `string`; tag/vault ids are `number`. Match these exactly.

### Components, state, routing
- Pages compose **local hooks + feature components** (the DocumentsPage pattern: `useDocumentPolling`/`useBulkSelection` + `<DocumentTable/>`/`<TagFilter/>`). Keep pages as slim orchestrators.
- State via **Zustand** (`create<T>((set, get) => ({...}))`); `persist` only for durable state (auth token), never fast-changing streams.
- Routes are lazy (`lazy(() => import(...))`) under `<Suspense>`, wrapped in `ProtectedRoute` + `MainAppShell` in `App.tsx`.
- Styling: Tailwind classes + `cn()` from `lib/utils.ts`; use `formatFileSize`/`formatDate` from `lib/formatters.ts`.

### State selectors and zustand upgrades
- Array/object selectors must be stable across renders. In **zustand 5** the `equalityFn` second argument to `useStore(selector, equalityFn)` is silently ignored; use `useStore(useShallow(selector))` from `zustand/shallow` instead. Existing selectors in `frontend/src/stores/` use `useShallow` to avoid unstable references.
- Regenerate lockfiles with the same Node release CI pins (the exact version lives in `.github/workflows/ci.yml` under `setup-node` and is enforced by `scripts/check_runtime_contract.py`); lockfiles produced by a different npm may be rejected by CI.
- Keep the top-level `vite` dependency aligned with the `vitest` range (check `frontend/package.json`); the Frontend job's toolchain-graph step fails the build when they disagree.

### TypeScript & lint
- `tsconfig` is `strict` with `noUnusedLocals`/`noUnusedParameters`. Use `import type` for type-only imports.
- Lint is **zero-warning**: `eslint src --max-warnings 0`. `react-hooks/exhaustive-deps` is enforced.
- Run `npm run typecheck`, `npm run lint`, `npm test`, and `npm run build`. The typecheck and build scripts use the pinned native TypeScript compiler. ESLint uses the classic TypeScript API.

---

## 4. Multi-agent skill layout

Three agent runners operate in this repo; each loads skills from its own tree:

| Runner | Skill dir | Entry doc |
|---|---|---|
| Claude Code | `.claude/skills/` | `CLAUDE.md` (imports `AGENTS.md`) |
| Codex | `.agents/skills/` | `AGENTS.md` |
| opencode-swarm | `.opencode/skills/` (plugin skills only; natively discovers `.claude/skills/` and `.agents/skills/` too) | `AGENTS.md` |

Repo-specific skills worth knowing: `commit-pr` (branch/commit/PR protocol), `ci-compatibility-audit` (reproduce CI locally), `config-env-contract-check`, `review-finding-validator`, `engineering-conventions` (this doc), `writing-tests` (see `docs/engineering/testing.md`).

**When adding or changing a repo-specific skill, create it in its canonical tree** — `.agents/skills/` for repo-specific skills (the tree Codex/ZCode discover natively) — and give it a thin pointer SKILL.md in `.claude/skills/` so Claude Code discovery finds it (the adapter pattern `codebase-review-swarm` already uses). Never keep a second full copy of a skill in another tree. Skills explicitly tied to *other* projects (e.g. an "opencode-swarm internals" skill) do not belong here.

The full skill specification — scope categories (repo-specific vs runner-specific vs framework-vendored vs adapter vs generated), the canonical-homes table, frontmatter shape, the thin-pointer adapter pattern, the `.secretscanignore` validation contract, and the AC traceability format — lives in `docs/engineering/skill-conventions.md`. Canonical-home and pointer integrity is enforced by `backend/tests/test_skill_tree_collapse.py`.

---

## 5. Branch / commit / PR

Use the `commit-pr` skill. In short: default branch `master`; feature branch prefix matches the runner (`claude/`, `codex/`); conventional commit titles (`feat`/`fix`/`test`/`docs`/`refactor`/`chore`); draft PRs against `master` with `## Summary` + `## Test plan`; never `git push --force` (use `--force-with-lease`); keep session/IDE artifacts out of commits.

Before any push or PR, run `ci-compatibility-audit` so CI gates pass locally first.
