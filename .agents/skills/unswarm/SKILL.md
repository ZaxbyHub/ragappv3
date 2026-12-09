---
name: unswarm
description: Disable swarm mode for the current session and return to normal behavior.
disable-model-invocation: true
---

# /unswarm

Disable swarm mode for the current session.

## Steps
1. If `.claude/session/swarm-mode.md` exists, delete it from the working tree.
   This is the marker `CLAUDE.md` checks. The file is tracked in git and
   enables swarm mode by default for the repository, so never stage or commit
   the deletion; restore it with `git restore .claude/session/swarm-mode.md`
   (or `/swarm`) when the session ends or before committing.
2. Confirm that swarm mode is now disabled.
3. Resume normal agent-runner behavior for future tasks.
