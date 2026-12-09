# fix(skills): workflow skills stop citing nonexistent steps, unsafe git practices and stale templates (#760)

## What changed

- **issue-tracer PR template** (`.agents/skills/issue-tracer/assets/pr-template.md`,
  plus the byte-identical asset copy under `.claude/skills/issue-tracer/`) now
  carries the `## Summary`, `## Test plan` and `## Closure evidence` sections
  that commit-pr's PR body contract requires. The root-cause, fix, risk and
  regression-protection content survives as `###` subsections. Its guidance
  paragraph is an HTML comment, so a copied template does not publish it.
- **gh-issues** (`.claude/skills/gh-issues/SKILL.md`) no longer tells agents to
  clear the global git credential helper or to embed `$GH_TOKEN` in a remote
  URL, where it would be saved in `.git/config`. Each push now gets the token
  from a credential helper that applies to that one command and reads
  `GH_TOKEN` from the environment. The fork remote is added without a token.
  Whatever the fork mode, preflight now scrubs both remotes the old skill
  tokenized (`origin` and `fork`): each URL or pushurl that embeds
  credentials is reset with `git config --replace-all` (or removed with
  `--unset-all`) without printing it. Token resolution (Phase 2 and both
  sub-agent prompts) loads the token from
  `~/.openclaw/openclaw.json`, falling back to `/data/.clawdbot/openclaw.json`
  when the first yields nothing, straight into `GH_TOKEN` without printing
  it, and token checks test that `GH_TOKEN` is set instead of echoing it.
  The earlier `export A || export B` form never reached the fallback,
  because `export` succeeds even when the first read fails.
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
  claims are gone, and `loop.md` is described as read by no hook (and no
  longer as a "ship loop"). `references/worktree-setup.md` now branches from
  `origin/master` (the repo has no `main`) and names branches with
  commit-pr's runner prefix (`claude/` or `codex/`) instead of `feat/`.
- **swarm** (`.agents/skills/swarm/SKILL.md`) no longer claims that it "does
  not permanently change project behavior". It now says that
  `.claude/session/swarm-mode.md` is tracked and turns swarm mode on by default
  for the repo. The tracked contract and its enabled declaration are
  unchanged. `/swarm` and `/unswarm` (`.agents/skills/unswarm/SKILL.md`)
  used `.zcode/session/swarm-mode.md`, which `CLAUDE.md` never read. They now
  use the paths `CLAUDE.md` checks: swarm mode is on when the tracked
  `.claude/session/swarm-mode.md` exists and `.claude/session/swarm-off` does
  not. `/unswarm` creates `.claude/session/swarm-off` (gitignored, so it
  never reaches a commit) instead of deleting the tracked marker, and
  `/swarm` removes it, restoring `swarm-mode.md` only if it is missing.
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
  instead of `.Codex/agents/issue-tracer.md`, and names the trace root per
  runner: `.claude/issue-traces/` for Claude Code (matching the agent) and
  `.Codex/issue-traces/` for Codex and other runners.
- **issue-tracer critic templates.** The `06-critic-review.md` template in
  `references/evidence-artifacts.md` now uses the same `## ` headings as the
  critic-gate fallback template: Verdict, Evidence Sufficiency, Plan
  Correctness, Unwired Functionality, Edge Cases, Test Gaps, Scope Risk and
  Required Revisions.
- **swarm-pr-review** (`.agents/skills/swarm-pr-review/SKILL.md`) no longer
  requires the opencode-swarm plugin artifacts `bun:test` and
  `.swarm/repo-graph.json`. The test-infrastructure lane now names
  Vitest/pytest. Impact cones come from the fallback search, because the repo
  keeps no prebuilt graph. Its description no longer calls the review
  "graph-guided", the dependency lane checks Node/npm and Python 3.11 runtime
  compatibility instead of Node/Bun, and the verifier table no longer cites a
  `/swarm metrics` command this repo does not ship.
- **Copilot PR publication hook (AC13).** `.github/hooks/pr-publication-gate.json`
  registered its entry with `"matcher": "*"`, an invalid regex, so Copilot
  skipped the entry and the gate never ran. The entry now uses the documented
  `bash` and `powershell` command fields. `scripts/copilot-pr-publication-gate.py`
  parses the structured `toolArgs` (a JSON string or object) and gates only
  the `bash`/`powershell` tools' `gh pr create|new|edit` commands. A
  quote-aware scanner splits the shell command into simple commands with the
  tool's own rules (bash: `\` escapes and `\`-newline continuations;
  PowerShell: backtick escapes and continuations, `''`/`""` quote escapes,
  here-strings, and `\` as a literal path character). Quoted separators stay
  inside their argument, unquoted `&&`, `||`, `;`, `|`, `&`, `(`, `)` and
  newlines end a command, and `#` starts a comment only at the start of a
  word. It gates every `gh`, `gh.exe` or path-qualified gh invocation
  (`gh [flags] pr [flags] create|new|edit`, so `-R/--repo` before or after
  `pr` is skipped), recurses into `bash|sh|zsh|dash -c CMD` and
  `pwsh|powershell -Command CMD` up to three levels deep, and reads each
  invocation's last `--body`/`--body-file` flag (gh keeps the last), so a
  flag of another command such as `git checkout -b` or `git commit -F` is
  never taken as the PR body. It denies with the documented JSON
  `permissionDecision: "deny"` plus exit code 2 when the body lacks a
  `## Summary` or `## Test plan` heading line (CRLF line endings are
  accepted), or lacks a `## Closure evidence` heading line while closing an
  issue (detected with `extract_close_refs` from
  `scripts/check_closure_evidence.py`). It is a best-effort guardrail and the
  only automated check of these sections: no CI job checks `## Summary` or
  `## Test plan`, and the CI `Closure evidence` workflow checks closing PRs'
  evidence in warn mode by default. The descriptions in `.github/skills/commit-pr/SKILL.md` (which now links to the
  canonical `.agents/skills/commit-pr/SKILL.md`),
  `.github/agents/ci-fixer.agent.md` and `.github/agents/issue_tracer_2.md`
  now say so. Tests: `backend/tests/test_copilot_pr_publication_gate.py`.
- **Pre-existing doc fixes in the touched files** (maintainer go-ahead):
  `.github/agents/ci-fixer.agent.md` lists `## Closure evidence` among the
  commit-pr PR body sections when the PR closes an issue, and
  `CONTRIBUTING.md` "Filing follow-up issues" cites the issue-tracer closure
  contract that exists (the "No-Gap Closure Checklist" and "Closure
  reconciliation" clause in `.agents/skills/issue-tracer/SKILL.md`) instead
  of a nonexistent `references/full-resolution-contract.md`. The swarm
  skill's notes no longer call the tracked marker a per-session file.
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
  leaves the body unchanged and passes. Commands nested in
  `bash -c '...'` / `pwsh -Command '...'` are gated the same way. Bodies the
  gate cannot inspect are denied with a reason that names the problem: a body
  from stdin (`--body-file -`) or from a variable or command substitution
  (`"$BODY"`, `$body`, `$(cat pr.md)`); a body file that is missing,
  unreadable, not a regular file (for example a FIFO) or larger than 256 KiB;
  a body file that an earlier command in the same shell call writes or
  references (the gate reads the file before the call runs, so write it in a
  separate tool call); and a relative body file after an earlier `cd` whose
  target is not literal (`$VAR`, `~`, `-`, `popd`). A literal `cd DIR`
  earlier in the call is followed. A PowerShell body built with `` `n ``
  escapes is not decoded; the deny reason says to use a here-string or
  `--body-file`. A command that only mentions `gh pr create|new|edit` as text
  outside any parseable command (for example inside `eval` or a commit
  message) is denied. Other shell commands, including `gh pr ready`, are
  unaffected. The hook first checks for a working Python 3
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

  For each remote it names, reset the URL (`--replace-all` also handles a
  remote with several URL values, where `git remote set-url` fails):

  ```
  git config --replace-all remote.<remote>.url https://github.com/<owner>/<repo>.git
  ```

  Then remove a push URL that carries credentials, again without printing it:

  ```
  git config --get-all remote.<remote>.pushurl | grep -Eq 'https?://[^/@]*@' && git config --unset-all remote.<remote>.pushurl
  ```

  If
  `git config --global credential.helper` is now empty, restore the helper you
  used before. Treat any token that was saved this way as exposed and rotate
  it.
- Any trace artifacts under `.claude/issue-traces/` that were already written
  locally are now ignored rather than shown as untracked.

## Known caveats

- **Copilot shell sessions can outlive one tool call.** The gate resolves a
  relative `--body-file` against the event `cwd` and follows a literal `cd`
  earlier in the same command. If an earlier tool call ran `cd` in a
  persistent Copilot shell session, gh runs somewhere else and may read a
  different file than the gate did. Pass an absolute `--body-file` path, or
  an inline body, after changing directory in an earlier call.

- The runner-specific skills (gh-issues, ship, autonomous-loops) stay in their
  `.claude` tree (AC12, `backend/tests/test_skill_tree_collapse.py`).
- New coverage: `backend/tests/test_j07_workflow_skill_drift.py`, with one test
  per AC1–AC11. AC3 scans every `*.md` under `.claude/skills/ship/`, not
  just SKILL.md. It only reads files and runs read-only git commands
  (`ls-files`, `check-ignore`). AC13 is covered by
  `backend/tests/test_copilot_pr_publication_gate.py`.
