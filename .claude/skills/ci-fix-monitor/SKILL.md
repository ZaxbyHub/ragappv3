---
name: ci-fix-monitor
description: Monitor and fix CI on an open RAGAPPv3 pull request until every required check is green. Load when asked to watch CI, diagnose red checks, or drive a PR to passing. Covers job triage, diagnose-before-fix, and re-push or rebase. Adapter pointing to the canonical repo skill; refer to that for the full protocol.
metadata:
  adapter_for: ".agents/skills/ci-fix-monitor/SKILL.md"
---

# ci fix monitor (Claude Code adapter)

This is a thin pointer to the canonical skill at
`.agents/skills/ci-fix-monitor/SKILL.md`. Claude Code runners should load the canonical SKILL.md
there for the full protocol; this adapter exists only so Claude Code's
`.claude/skills/` discovery finds the skill.

Canonical tree for repo-specific skills: `.agents/skills/` (see
`docs/engineering/skill-conventions.md`).
