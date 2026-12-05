---
name: authz-bridging-exceptions
description: "Preserve auth errors and correctly await active-user test overrides in the JWT/service-account authentication bridge. Adapter pointing to the canonical repo skill; refer to that for the full protocol."
metadata:
  adapter_for: ".agents/skills/authz-bridging-exceptions/SKILL.md"
---

# authz bridging exceptions (Claude Code adapter)

This is a thin pointer to the canonical skill at
`.agents/skills/authz-bridging-exceptions/SKILL.md`. Claude Code runners should load the canonical SKILL.md
there for the full protocol; this adapter exists only so Claude Code's
`.claude/skills/` discovery finds the skill.

Canonical tree for repo-specific skills: `.agents/skills/` (see
`docs/engineering/skill-conventions.md`).
