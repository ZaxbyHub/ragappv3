Use when: Phase 6 — final verification before declaring completion
Priority: P0
Impact: Without the checklist, incomplete work ships as "done" and the completion promise fires prematurely

---

# Completion Checklist

Before declaring done, verify:

## All builds (always required)

- [ ] **Ran the `ci-compatibility-audit` skill** (mirrors this repo's CI gates
      locally: backend `ruff check .`, frontend typecheck/lint/test/build,
      quality contract scripts) and every gate is green BEFORE pushing or
      opening the PR. This prevents the push → CI-fail → fixup-commit round trip.
- [ ] All tests passing
- [ ] Type checking passing
- [ ] Linting passing
- [ ] Formatting clean
- [ ] No `TODO` or `FIXME` comments left from implementation
- [ ] Documentation is up-to-date and accurately reflects the final implementation (Phase 4 docs maintenance rule)

## If a PR exists

- [ ] PR description is comprehensive, up-to-date, and matches the `/commit-pr` PR Body Template (`## Summary`, `## Test plan`, and `## Closure evidence` when it closes an issue; self-contained, stateless)
- [ ] Changelog entries created for published package changes (if applicable)
- [ ] All reviewer feedback threads resolved (accepted or declined with reasoning)
- [ ] CI/CD pipeline green

## Completion report

Report completion status to the user with a summary of:
- PR URL (if a PR was created)
- TLDR of what was built
- ANY deviations from the 'SPEC.md' and reasoning/context for that drift
- Any issues relating to environment, devops, or tools available
