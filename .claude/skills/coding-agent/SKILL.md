---
name: coding-agent
description: Run Codex CLI, Claude Code, OpenCode, or Pi Coding Agent via background process for programmatic control.
---

# Coding Agent

Use the current runner’s task or subprocess API to delegate a scoped change or a read-only review. Supply the worktree, requested outcome, allowed paths, and the tests the worker should report. Use the runner’s native session controls to monitor and stop background work. Follow the repository’s process limits.

## Implementation

Run the requested coding CLI from the intended worktree with its current permissions. For example, from the worktree root run `codex exec "Add a regression test for the reported settings issue"`. For multiple edits, give each worker disjoint files or an isolated worktree. Verify the returned diff and test result in the primary session.

## CLI entry points

From the intended worktree, use the executable already configured for the requested provider:

| Runner | One-shot entry point |
| --- | --- |
| Codex | `codex exec "Your task"` |
| Claude Code | `claude -p "Your task"` |
| OpenCode | `opencode run "Your task"` |
| Pi | `pi -p "Your task"` |

In Claude Code, use the shell tool’s `run_in_background` parameter for a bounded background command. Use `/tasks` to inspect background work in an interactive session. Use an interactive terminal for prompts that require live input. For a background session, retain its ID and use the host’s session API to check output, report a blocker or stop the owned process.

## Review and publication

Review the pull request against its actual base and head. For a local branch based on this repository’s default branch, `codex review --base origin/master` reviews the branch diff. Use `git worktree add -b codex/topic path/to/worktree origin/master` for isolated work. Follow `commit-pr` for validation and publishing when the user requests a pull request. Open the PR as a draft against `master`.

Report meaningful progress and any blocker that needs a decision. Before closing, collect the worker’s validation results and verify that its session has stopped.
