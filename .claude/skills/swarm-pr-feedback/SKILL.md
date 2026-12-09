---
name: swarm-pr-feedback
description: "Ingest and resolve known pull request feedback with skeptical source verification. Use when addressing pasted PR feedback, GitHub review comments or threads, requested changes, CI/check failures, merge conflicts, stale PR branches, or PR follow-up work that must close all known issues without dropping findings, then drive the PR to green CI, merge, session retrospective, and memory closeout. Supports multi-round bot reviews (a new bot review after every push) via the iterative pattern documented in the body. Stage A (structural pre-checks) and Stage B (reviewer + test_engineer) gates and the reviewer + critic closeout gate are MANDATORY for any change made as part of this process. audience: swarm-plugin swarm-contract-digest: "14435f69b96c". Adapter pointing to the canonical repo skill; refer to that for the full protocol."
metadata:
  adapter_for: ".agents/skills/swarm-pr-feedback/SKILL.md"
---

# swarm-pr-feedback (Claude Code adapter)

This is a thin pointer to the canonical skill at
`.agents/skills/swarm-pr-feedback/SKILL.md`. Claude Code runners should load the canonical SKILL.md
there for the full protocol; this adapter exists only so Claude Code's
`.claude/skills/` discovery finds the skill.

Canonical tree for repo-specific skills: `.agents/skills/` (see
`docs/engineering/skill-conventions.md`).
