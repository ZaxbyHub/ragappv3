---
name: unswarm
description: Disable swarm mode in this clone (it stays off across sessions until /swarm) and return to normal behavior.
disable-model-invocation: true
---

# /unswarm

Disable swarm mode in this clone. It stays off across sessions until `/swarm`
is run.

## Steps
1. Create the empty file `.claude/session/swarm-off` (create
   `.claude/session/` first if needed). `CLAUDE.md` turns swarm mode off
   while it exists. It is gitignored, so it never reaches a commit. Do not
   delete or edit `.claude/session/swarm-mode.md`: that marker is tracked and
   enables swarm mode by default for the repository. `/swarm` deletes
   `.claude/session/swarm-off` again.
2. Confirm that swarm mode is now disabled.
3. Resume normal agent-runner behavior for future tasks.
