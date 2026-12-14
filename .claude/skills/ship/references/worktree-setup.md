Use when: Setting up an isolated development environment (Phase 0 — worktree creation)
Priority: P0
Impact: Work bleeds into main directory

---

# Worktree Setup

## Why a worktree

A git worktree creates a separate working directory on its own branch while sharing the same `.git` directory. This keeps feature work isolated from the user's main working directory, where they may be doing other work.

## Decision table

Determine which action to take based on the current environment:

| Condition | Action |
|---|---|
| Already in a worktree or feature branch (e.g., invoked via Conductor, or user set up the branch manually) | Skip worktree creation. Verify branch is not `main`/`master`. Proceed to dependency installation. |
| In a container (`/.dockerenv` exists, or container-specific env vars like `CONTAINER=true` are set) | Skip worktree creation — containers typically lack the multi-directory structure worktrees need. If on `master`, create a feature branch: `git checkout -b <prefix><feature-name>`. Proceed to dependency installation. |
| On `main`/`master` in the primary repo | Create a new worktree (see procedure below). |
| Ambiguous | Run `git worktree list` and `git branch --show-current` to determine which condition applies. |

**Feature name derivation:** Derive `<feature-name>` from the user's argument (feature description or SPEC.md filename). Use kebab-case. If a GitHub issue exists, include its number: `<prefix>760-feature-name`. If ambiguous, ask the user.

**Branch prefix:** `<prefix>` follows commit-pr's branch rule (`.agents/skills/commit-pr/SKILL.md`): `claude/` for Claude Code, `codex/` for Codex, unless the user requests another prefix.

After this step, all subsequent phases operate from the feature workspace — specs, evidence, and state files all land here.

## Create the worktree

From the main repo directory:

```bash
git fetch origin master
git worktree add ../<feature-name> -b <prefix><feature-name> origin/master
cd ../<feature-name>
```

## Install dependencies

Detect the package manager from `package.json`'s `packageManager` field (e.g., `pnpm@10.10.0`, `yarn@4.1.0`). If a specific version is pinned, use `npx <pm>@<version> install` to avoid lockfile mismatches. Using the wrong version can strip overrides from the lockfile, causing CI failures.

```bash
# Example for a pnpm-pinned repo:
npx pnpm@<version> install
```

Verify the lockfile is clean:
```bash
npx <pm>@<version> install --frozen-lockfile
```

If this fails, regenerate:
```bash
rm <lockfile>   # pnpm-lock.yaml, yarn.lock, package-lock.json
npx <pm>@<version> install
```

**Note:** Dependency installation and build verification may also be handled by the implementation skill at the start of its execution phase. This step ensures the worktree is usable immediately; the implementation skill's check is idempotent.

## Build and verify

Run the repo's quality gate commands to confirm the worktree is healthy:

```bash
<typecheck-cmd>   # e.g., pnpm typecheck
<test-cmd>        # e.g., pnpm test --run
```

Use the commands discovered during capability detection, not hardcoded defaults.

## Cleanup (after PR is merged)

From the main repo:
```bash
git worktree remove ../<feature-name>
git branch -d <prefix><feature-name>
git worktree prune
```

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| Lockfile config mismatch in CI | Wrong package manager version used in worktree | Delete lockfile, reinstall with pinned version |
| Lockfile has unexpected changes | Major version mismatch (e.g., pnpm 9 vs 10) | Always use `npx <pm>@<pinned-version>` in worktrees |
| `Cannot create worktree: branch already exists` | Stale branch from previous run | `git branch -D <prefix><feature-name>` then retry (confirm with user first) |
| Build fails in worktree but not in main | Missing env vars or config | Copy `.env` from main repo or create from `.env.example` |
