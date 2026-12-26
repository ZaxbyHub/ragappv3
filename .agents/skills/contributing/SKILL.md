---
name: contributing
description: >
  End-to-end contribution workflow for RAGAPPv3 (KnowledgeVault). Load before
  creating branches, commits, or PRs. Covers branch hygiene against master,
  conventional commits, CI validation, and where to go for publication. This repo is Python/FastAPI +
  npm/Vite — there is NO release-please, biome, bun, or dist-check.
---

# Contributing to RAGAPPv3 (KnowledgeVault)

The human-facing version of this process is `CONTRIBUTING.md`; the agent entry
point is `AGENTS.md`. This skill is the actionable checklist. For the actual
commit/push/PR mechanics (staging, force-with-lease, draft PRs, review
follow-up), defer to **`.claude/skills/commit-pr/SKILL.md`** — do not duplicate
it here.

## 1. Branch setup

- **Base branch is `master`.** Branch from the latest `origin/master`.
- Branch names: short, prefixed slugs, e.g. `fix/tag-cascade`, `feat/bulk-export`.
  Agent runners may use a runner prefix (`claude/…`, `codex/…`) per `commit-pr`.

```bash
git fetch origin master
git checkout -b fix/<short-slug> origin/master
```

## 2. Commit message format (Conventional Commits)

`type(scope): lowercase description` — no trailing period.

Allowed `type` values in this repo (per `CONTRIBUTING.md`):

| Type | Use for |
|------|---------|
| `feat` | new user-visible behavior |
| `fix` | bug fix |
| `test` | tests only |
| `docs` | documentation only |
| `refactor` | non-behavioral restructuring |
| `chore` | tooling / housekeeping |

Examples:
- `fix(tags): cascade-delete tag rows when a vault is removed`
- `feat(export): add bulk vault export endpoint`
- `test(auth): cover refresh-token rotation negative paths`

Stage explicit paths. Do not commit IDE files, local settings, `.env`, or
generated artifacts.

> There is **no** conventional-commit CI linter and **no** PR-title check job in
> this repo — but `master` history and the human reviewers expect the format, so
> follow it.

## 3. Reproduce the CI checks

Use `ci-compatibility-audit` for the full job and command inventory from
`.github/workflows/ci.yml`, including the path-filtered smoke and native jobs.

### Backend (from `backend/`)

```bash
ruff check .
pytest -q tests/test_tags_routes.py  # example focused check
```

Hosted Backend runs the full `tests/` suite with an inline coverage gate.
Use the CI mirror to run the full command.

> **Python 3.11.** CI pins 3.11. On a newer local interpreter some tests fail
> with `RuntimeError: There is no current event loop` — a local-interpreter
> artifact, not a regression. Use a 3.11 venv. (See `running-tests` /
> `writing-tests`.)

### Frontend (from `frontend/`)

```bash
npm run typecheck
npm run lint        # zero-warning gate: eslint src --max-warnings 0
npm test            # vitest run
npm run build       # native TypeScript and Vite build (CI also runs two subpath builds)
```

### Quality contracts (from repo root)

Run the full Quality contracts command list in the `Local Mirror Commands` section of `ci-compatibility-audit`; conditional jobs are only expected when their path filters match. Explain each expected filtered skip and resolve every required/pending check before calling validation complete.

`check_pr_scope_drift.py` flags drift such as auth tests changed without matching
auth runtime/doc changes, and CI/tooling changes without a contract update — fix
the underlying drift rather than gaming the diff.

### SAST (from repo root; `bandit` is in `backend/requirements-dev.txt`)

```bash
python scripts/run_bandit.py
# Fails only on NEW findings vs backend/security/bandit-baseline.json.
# Never accept findings by updating the baseline without maintainer approval.
# Confirm each finding is real and in scope, fix it where practical, or obtain
# explicit maintainer approval plus per-ID justification before baseline change.
```

For the authoritative, always-current CI-mirror command list, run the
`ci-compatibility-audit` skill before pushing.

## 4. Testing expectations

New behavior ships with tests that assert **real behavior**:
- Backend: status **and** response body **and** DB state change.
- Frontend: callback args / DOM, not just "it rendered".

Cover negative paths (403/422, cross-vault isolation, cascade deletes).
Security-sensitive code gets `*_adversarial` companion tests. See `writing-tests`
and `docs/engineering/testing.md`.

## 5. Open the PR

- **Base branch: `master`.** Default to a **draft** PR unless the user asks for
  ready-for-review.
- PR body includes `## Summary` (1–3 bullets: what + why) and `## Test plan`
  (a checklist of commands run and their results); when the PR closes an
  issue, it also names `## Closure evidence` per
  `docs/ci/closure-evidence-gate.md` (checked by the CI closure-evidence gate).
- Never `git push --force` to a shared branch; use `--force-with-lease` to
  rewrite your own PR branch.

For the full publication flow — scoped staging, validation per change type,
review-finding handling, push safety, and PR body template — **load
`.claude/skills/commit-pr/SKILL.md`** and follow it.

There is no mandatory release-note file for each PR. When a change warrants
a release note, put its fragment in `docs/releases/pending/`.

## What this repo does NOT have

Do not invent or look for these — they belong to other repos:

- ❌ release-please, `CHANGELOG.md` automation, `.release-please-manifest.json`
- ❌ biome (lint is **eslint**; format is part of lint)
- ❌ bun / `bun:test` (backend is pytest; frontend is Vitest)
- ❌ `dist-check` / committed build output
- ❌ a full application test matrix across operating systems. The Windows
  stop harness and Windows/macOS native lock installs are separate checks.
- ❌ a PR-title / conventional-commit CI linter
- ❌ `.swarm/` evidence artifacts

## Checklist

- [ ] Branch created from latest `origin/master` with a prefixed slug
- [ ] Commits follow `type(scope): lowercase description`
- [ ] Backend: `ruff check .`, changed-area tests, and the full CI-mirror suite pass from `backend/`
- [ ] Frontend: `typecheck`, `lint`, `test`, `build` pass (from `frontend/`)
- [ ] Quality contracts: the `ci-compatibility-audit` command list passes from the repo root
- [ ] New/updated tests assert real behavior and cover negative paths
- [ ] PR targets `master`, is a draft by default, has `## Summary` + `## Test plan` (+ `## Closure evidence` when it closes an issue)
- [ ] Publication done via `commit-pr`
