---
name: commit-pr
description: >
  Mandatory publication protocol for the GitHub Copilot coding agent and custom
  Copilot agents in ragappv3. Load when assigned to an issue or when committing,
  pushing, opening/updating/readying a PR, or closing out remote CI. Routes to
  the single canonical commit-pr source of truth.
---

# Commit PR (GitHub Copilot adapter)

This repository has exactly **one** publication workflow, and it is mandatory.

This file is a discovery shim so the GitHub Copilot agent can find the workflow
under a `.github/skills` path. It is **not** the source of truth and
intentionally duplicates none of the contract. The canonical, authoritative
protocol is
[`../../../.agents/skills/commit-pr/SKILL.md`](../../../.agents/skills/commit-pr/SKILL.md).

Read and follow, in order:

1. [`../../../AGENTS.md`](../../../AGENTS.md) — root engineering contract
2. [`../../../docs/engineering/conventions.md`](../../../docs/engineering/conventions.md) — engineering conventions
3. [`../../../.agents/skills/commit-pr/SKILL.md`](../../../.agents/skills/commit-pr/SKILL.md) — **single source of truth**

If instructions ever conflict, precedence is: `AGENTS.md` →
`docs/engineering/conventions.md` → `.agents/skills/commit-pr/SKILL.md` → this
file.

Do not commit, push, run `gh pr create`, `gh pr edit`, or `gh pr ready`, edit a
PR body, mark a PR ready, or claim CI/merge readiness until the canonical
`commit-pr` checklist is satisfied.

The required PR title, branch hygiene, scoped staging, validation suite
(targeted `pytest`, `npm test`, `ruff check .`, `npm run typecheck`/`lint`/`build`),
draft/ready behavior (default draft against `master`), and CI closeout rules all
come from
[`../../../.agents/skills/commit-pr/SKILL.md`](../../../.agents/skills/commit-pr/SKILL.md).
The PR body must include `## Summary` and `## Test plan`, plus `## Review
follow-up` only when addressing review feedback and `## Closure evidence` when
the PR closes an issue. The `pr-publication-gate` hook is a best-effort
guardrail: it denies `gh pr create|new|edit` when the body lacks `## Summary` or
`## Test plan`, or lacks `## Closure evidence` while closing an issue. It runs
only for Copilot CLI / cloud agent. No CI job checks `## Summary` or
`## Test plan`; the CI `Closure evidence` workflow checks the closure evidence
of `Closes #N` PRs but runs in warn mode by default (non-blocking). The
commit-pr checklist is therefore the contract you must satisfy yourself; do not
work around the hook or the CI checks.
