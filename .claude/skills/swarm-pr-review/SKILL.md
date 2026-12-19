---
name: swarm-pr-review
description: "Run a graph-guided, tool-augmented PR review using context packing, parallel exploration, mandatory repository-agnostic risk-family coverage with dispatch scaled to diff size and risk, independent reviewer validation, critic challenge, and metrics writeback. Use for deep pull request review with low false-positive tolerance and high recall in any repository, on any agent harness (structured lane controller, native parallel subagents, or single-context sequential passes). Adapter pointing to the canonical repo skill; refer to that for the full protocol."
metadata:
  adapter_for: ".agents/skills/swarm-pr-review/SKILL.md"
---

# swarm-pr-review (Claude Code adapter)

This is a thin pointer to the canonical skill at
`.agents/skills/swarm-pr-review/SKILL.md`. Claude Code runners should load the canonical SKILL.md
there for the full protocol; this adapter exists only so Claude Code's
`.claude/skills/` discovery finds the skill.

Canonical tree for repo-specific skills: `.agents/skills/` (see
`docs/engineering/skill-conventions.md`).
