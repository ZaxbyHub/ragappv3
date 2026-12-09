# PR Description Template

<!--
Section headings follow the commit-pr PR body contract
(`.agents/skills/commit-pr/SKILL.md`, "PR Body Template"). Add
`## Review follow-up` (between `## Test plan` and `## Closure evidence`) only
when addressing review feedback.
-->

## Summary

- [1-3 bullets: what changed and why]

### Root Cause

[One paragraph explaining what was broken, where, and why. Include file paths, symbols, line ranges, and triggering conditions.]

### Fix

[Concise description of the minimal patch and why it is necessary and sufficient.]

- [Specific code change]
- [Specific code change]
- [Specific code change]

### Risk and Rollback

- Risk level: [low/medium/high]
- Rollback: [revert commit / disable flag / restore config / migration rollback]
- Residual risk: [none or explicit risk]

## Test plan

- [x] Regression test: `[command]` -- PASS
- [x] Impacted suite: `[command]` -- PASS
- [x] Lint/type/build/security checks: `[commands]` -- PASS

### Regression Protection

- [New/updated test path and scenario]
- [Negative/boundary/adversarial case if relevant]
- [Test drift review result]

## Closure evidence

Closes #[issue-number]
Closure evidence: backend/tests/test_[thing].py::test_[name] -- fails on the
pre-fix commit, passes on this PR head (see `docs/ci/closure-evidence-gate.md`).
