# fix(skills): workflow skills stop citing nonexistent steps, unsafe git practices and stale templates (#760)

## What changed

- **issue-tracer PR template** (`.agents/skills/issue-tracer/assets/pr-template.md`,
  plus the byte-identical asset copy under `.claude/skills/issue-tracer/`) now
  carries the `## Summary`, `## Test plan` and `## Closure evidence` sections
  that commit-pr's PR body contract requires. The root-cause, fix, risk and
  regression-protection content survives as `###` subsections.
- **gh-issues** (`.claude/skills/gh-issues/SKILL.md`) no longer tells agents to
  clear the global git credential helper or to embed `$GH_TOKEN` in a remote
  URL, where it would be saved in `.git/config`. Each push now gets the token
  from a credential helper that applies to that one command and reads
  `GH_TOKEN` from the environment. The fork remote is added without a token,
  and preflight resets an existing `fork` remote whose URL embeds
  credentials, without printing it. Token checks test that `GH_TOKEN` is set
  instead of echoing it.
  PRs are still created through the REST API.
- **ship** (`.claude/skills/ship/SKILL.md`) names only skills that exist in
  this repo. The old names map as follows: `/implement` → `/swarm-implement`,
  `/pr` → `/commit-pr`, `/review` → `/swarm-pr-feedback` + `/ci-fix-monitor`,
  `/research` → `/research-first`, `/qa` → `/writing-tests` +
  `/running-tests`, and `/docs` → `/reviewing-doc-drift`. References to
  `/spec`, `/explore`, `/debug`, `/screengrabs` and `/cancel-ship` are gone,
  because the repo has no equivalent skills. The skill used to promise a
  stop/SessionStart hook that re-injects state, but no settings file
  installs one. It now says continuity comes from the on-disk state files
  and Phase 0 recovery. The same mapping covers the ship references
  (`.claude/skills/ship/references/*.md`) and the `ship-init-state.sh`
  header comment: `/browser`, `/implement`/`implement.sh`, `/qa`, `/review`,
  `/docs`, `/pr`, `/debug`, `/screengrabs`, `/cancel-ship` and the stop-hook
  claims are gone, and `loop.md` is described as read by no hook.
- **swarm** (`.agents/skills/swarm/SKILL.md`) no longer claims that it "does
  not permanently change project behavior". It now says that
  `.claude/session/swarm-mode.md` is tracked and turns swarm mode on by default
  for the repo. The tracked contract and its enabled declaration are
  unchanged. `/swarm` and `/unswarm` (`.agents/skills/unswarm/SKILL.md`) now
  write and delete `.claude/session/swarm-mode.md`, the marker `CLAUDE.md`
  checks, instead of `.zcode/session/swarm-mode.md`, which nothing reads;
  `/unswarm` says never to commit the deletion.
- **swarm-pr-subscribe** (`.opencode/skills/swarm-pr-subscribe/SKILL.md`) now
  cites commit-pr's real Step 8 instead of the nonexistent Step 6a. Its
  swarm-pr-feedback link now resolves to the canonical
  `.agents/skills/swarm-pr-feedback/SKILL.md`.
- **autonomous-loops** (`.claude/skills/autonomous-loops/SKILL.md`) drops
  references to the nonexistent `scripts/claw.js`, `/claw`, `/verify`,
  `skills/verification-loop/` and the renamed `continuous-agent-loop` skill.
  NanoClaw and Verification Loop are now described as upstream ECC tools that
  this repo does not ship.
- **`.gitignore`** ignores `.claude/issue-traces/`, the trace root of the
  Claude Code issue-tracer agent, next to `.Codex/`. The canonical
  issue-tracer SKILL.md now cites the real `.claude/agents/issue-tracer.md`
  instead of `.Codex/agents/issue-tracer.md`.
- **issue-tracer critic templates.** The `06-critic-review.md` template in
  `references/evidence-artifacts.md` now uses the same `## ` headings as the
  critic-gate fallback template: Verdict, Evidence Sufficiency, Plan
  Correctness, Unwired Functionality, Edge Cases, Test Gaps, Scope Risk and
  Required Revisions.
- **swarm-pr-review** (`.agents/skills/swarm-pr-review/SKILL.md`) no longer
  requires the opencode-swarm plugin artifacts `bun:test` and
  `.swarm/repo-graph.json`. The test-infrastructure lane now names
  Vitest/pytest. Impact cones come from the fallback search, because the repo
  keeps no prebuilt graph.
- **Copilot PR publication hook (AC13).** `.github/hooks/pr-publication-gate.json`
  registered its entry with `"matcher": "*"`, an invalid regex, so Copilot
  skipped the entry and the gate never ran. The entry now uses the documented
  `bash` and `powershell` command fields. `scripts/copilot-pr-publication-gate.py`
  parses the structured `toolArgs` (a JSON string or object) and gates only
  the `bash`/`powershell` tools' `gh pr create|new|edit` commands. It splits
  the shell command at `&&`, `||`, `;`, `|`, `&` and newlines, gates every
  `gh [global flags] pr create|new|edit` command in it, and reads each one's
  last `--body`/`--body-file` flag (gh keeps the last), so a flag of another
  command such as `git checkout -b` or `git commit -F` is never taken as the
  PR body. It denies with the documented JSON `permissionDecision: "deny"`
  plus exit code 2 when the body lacks a `## Summary` or `## Test plan`
  heading line, or lacks a `## Closure evidence` heading line while closing an
  issue (detected with `extract_close_refs` from
  `scripts/check_closure_evidence.py`). It is a best-effort guardrail and the
  only automated check of these sections: no CI job checks `## Summary` or
  `## Test plan`, and the CI `Closure evidence` workflow checks closing PRs'
  evidence in warn mode by default. The descriptions in `.github/skills/commit-pr/SKILL.md` (which now links to the
  canonical `.agents/skills/commit-pr/SKILL.md`),
  `.github/agents/ci-fixer.agent.md` and `.github/agents/issue_tracer_2.md`
  now say so. Tests: `backend/tests/test_copilot_pr_publication_gate.py`.
- **Deleted four stale working notes** from `.claude/session/`:
  `chat-fix-plan.md`, `phase3-precision-spec.md`, `swarm-review-report.md`
  and `swarm-review-state.md`. `swarm-mode.md` stays.

## Why

Agents follow these skills literally. Before this change, a template missed
the closure-evidence contract, a push recipe saved a token, commands and
steps were cited that don't exist, and a hook was promised that nothing
installs. Each of these sent agents down a broken or unsafe path.

## Migration steps

- **Copilot PR publication hook now runs.** For Copilot CLI and Copilot cloud
  agent users, the `pr-publication-gate` hook used to be skipped silently. It
  now runs before every `bash`/`powershell` tool call and denies any
  `gh pr create`, `gh pr new` or `gh pr edit` command whose PR body (from
  `--body`/`-b` or `--body-file`/`-F`) lacks a `## Summary` or `## Test plan`
  heading, or lacks a `## Closure evidence` heading while it closes an issue.
  A `gh pr edit` without a body flag (title, label or reviewer changes)
  leaves the body unchanged and passes. A body read from stdin
  (`--body-file -`) is denied because it cannot be inspected, as is a command that only mentions `gh pr create|new|edit` as text (for example
  inside `bash -c '...'` or a commit message). Other shell commands, including
  `gh pr ready`, are unaffected. The hook first checks for a working Python 3
  (`python3`/`python`, or `python`/`py` on PowerShell); when none runs (for
  example the Windows Store `python` alias or the macOS Command Line Tools
  stub), it lets the call through instead of failing every tool call closed.
  Other agent runners do not load the hook.
- **Scrub tokens saved by the old gh-issues instructions.** Earlier versions
  of `.claude/skills/gh-issues/SKILL.md` wrote the token into a remote URL
  (`https://x-access-token:<token>@github.com/...`), which git saved in
  `.git/config`, and cleared the global credential helper. In every clone
  where that skill ran, list the remotes whose URL carries credentials
  without printing the token:

  ```
  git remote -v | grep -E 'https?://[^/@]*@' | cut -f1 | sort -u
  ```

  For each remote it names, reset the URL:

  ```
  git remote set-url <remote> https://github.com/<owner>/<repo>.git
  ```

  If `git config --get-all remote.<remote>.pushurl` also carries credentials,
  remove it with `git config --unset-all remote.<remote>.pushurl`. If
  `git config --global credential.helper` is now empty, restore the helper you
  used before. Treat any token that was saved this way as exposed and rotate
  it.
- Any trace artifacts under `.claude/issue-traces/` that were already written
  locally are now ignored rather than shown as untracked.

## Known caveats

- The runner-specific skills (gh-issues, ship, autonomous-loops) stay in their
  `.claude` tree (AC12, `backend/tests/test_skill_tree_collapse.py`).
- New coverage: `backend/tests/test_j07_workflow_skill_drift.py`, with one test
  per AC1–AC11. AC3 scans every `*.md` under `.claude/skills/ship/`, not
  just SKILL.md. It only reads files and runs read-only git commands
  (`ls-files`, `check-ignore`). AC13 is covered by
  `backend/tests/test_copilot_pr_publication_gate.py`.
