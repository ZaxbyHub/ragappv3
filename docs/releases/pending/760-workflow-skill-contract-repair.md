# fix(skills): workflow skills stop citing nonexistent steps, unsafe git practices and stale templates (#760)

## What changed

- **issue-tracer PR template** (`.agents/skills/issue-tracer/assets/pr-template.md`;
  master has since collapsed the `.claude/skills/issue-tracer/` copy into a
  pointer adapter) now carries the `## Summary`, `## Test plan` and
  `## Closure evidence` sections that commit-pr's PR body contract requires,
  added to master's rewritten template: `## Tests` is now `## Test plan`,
  `## Issue Closure` is now `## Closure evidence` (the `Closes #N` line comes
  first in it, followed by the closure-evidence line), and its other sections
  are unchanged. Its title sits in an HTML comment, so a copied template
  publishes no extra `# ` heading.
- **gh-issues** (`.claude/skills/gh-issues/SKILL.md`) no longer tells agents to
  clear the global git credential helper or to embed `$GH_TOKEN` in a remote
  URL, where it would be saved in `.git/config`. Each push now gets the token
  from a credential helper that applies to that one command, is scoped to
  `https://github.com` (`-c credential.https://github.com.helper=...`), and
  reads `GH_TOKEN` from the environment. The fork remote is added without a
  token. Whatever the fork mode, preflight now scrubs both remotes the old
  skill tokenized (`origin` and `fork`): in each URL or pushurl value whose
  `http(s)` scheme (any letter case) carries `user[:token]@`, only that
  userinfo is removed; the scheme, host and path stay, so a remote is never
  pointed at another repository, and nothing is printed but the config key.
  Phase 1 now reads `origin` through a `sed` that drops embedded credentials
  before the URL is shown. Token resolution (Phase 2 and both sub-agent
  prompts, including their `0. SETUP` steps) runs only when `GH_TOKEN` is
  empty, so a token that is already set is kept: it loads the token with
  `jq` from `~/.openclaw/openclaw.json`, falling back to
  `/data/.clawdbot/openclaw.json` when the first yields nothing, straight
  into `GH_TOKEN` without printing it, and token checks test that
  `GH_TOKEN` is set instead of echoing it. The sub-agent `0. SETUP` steps no
  longer run an unconditional `export GH_TOKEN=$(node ...)` that replaced
  the token with an empty value when `/data/.clawdbot/openclaw.json` was
  missing. The earlier `export A || export B` form never reached the
  fallback, because `export` succeeds even when the first read fails.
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
  commit-pr's runner prefix (`claude/` or `codex/`) instead of `feat/`,
  including in its cleanup and troubleshooting commands and in the
  `ship-init-state.sh` example in `references/state-initialization.md`.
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
  Because the off-switch is a file in the clone, `/unswarm` now says swarm
  mode stays off in this clone, across sessions, until `/swarm` is run
  (both skills and their `.claude` adapter descriptions used to say "for
  the current session").
- **swarm-pr-subscribe** (`.opencode/skills/swarm-pr-subscribe/SKILL.md`) now
  cites commit-pr's real Step 8 instead of the nonexistent Step 6a. Its
  swarm-pr-feedback link now resolves to the canonical
  `.agents/skills/swarm-pr-feedback/SKILL.md`.
- **autonomous-loops** (`.claude/skills/autonomous-loops/SKILL.md`) drops
  references to the nonexistent `scripts/claw.js`, `/claw`, `/verify`,
  `skills/verification-loop/` and the renamed `continuous-agent-loop` skill.
  NanoClaw and Verification Loop are now described as upstream ECC tools that
  this repo does not ship.
- **issue-tracer agent trace root.** `.claude/agents/issue-tracer.md` now
  writes artifacts under `.agents/issue-traces/`, the root that master's
  `trace-init.sh` creates and adds to `.git/info/exclude` (it said
  `.claude/issue-traces/`, which no script uses). This PR's issue-tracer
  SKILL.md edits are superseded by master's rewrite.
- **issue-tracer critic templates.** Master's rewrite already gives the
  critic artifacts one heading source: `references/evidence-artifacts.md`
  defers `06-critic-review.md` to `references/critic-gate.md` and carries no
  second template, and each `### Fallback Invocation` reuses the template
  fenced above it. This PR's earlier heading edits are superseded; the AC9
  test now pins that single-source layout.
- **swarm-pr-review** (`.agents/skills/swarm-pr-review/SKILL.md`) no longer
  cites the opencode-swarm plugin artifact `.swarm/repo-graph.json` (the
  context-pack `source`, the impact-cone rule and the verifier-table row):
  impact cones come from the fallback search, because the repo keeps no
  prebuilt graph. Master's repository-agnostic rewrite had already dropped
  `bun:test`; this PR's other swarm-pr-review edits are superseded by it.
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
  word outside an open `${...}` or bash backtick span. It gates every `gh`, `gh.exe` or path-qualified gh invocation
  (`gh [flags] pr [flags] create|new|edit`, so `-R/--repo` before or after
  `pr` is skipped, as are other flags between `pr` and the subcommand), recurses into
  `bash|sh|zsh|dash [options] -c CMD` and
  `pwsh|powershell [parameters] -Command CMD` up to three levels deep (the
  command flag counts only before the shell's first operand, `-` or `--`;
  option values such as `-o pipefail` or `-ExecutionPolicy Bypass` are
  skipped unless they start with `-`), and reads each
  invocation's last `--body`/`--body-file` flag (gh keeps the last), so a
  flag of another command such as `git checkout -b` or `git commit -F` is
  never taken as the PR body. It denies with the documented JSON
  `permissionDecision: "deny"` plus exit code 2 when the body lacks a
  `## Summary` or `## Test plan` heading line (CRLF line endings are
  accepted), or lacks a `## Closure evidence` heading line while closing an
  issue (detected with `extract_close_refs` from
  `scripts/check_closure_evidence.py`). A heading that appears only inside an
  HTML comment or a fenced code block does not count, because it is not
  rendered as a section. It is a best-effort guardrail and the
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
  (`"$BODY"`, `$body`, `$(cat pr.md)`); a body file path with a leading `~`,
  a `$` (a variable or `$(...)`) or, in bash, a backtick (`~/pr.md`,
  `"$TMPDIR/pr.md"`, `"$env:TEMP\pr.md"`), which the gate does not expand,
  so the reason asks for a literal absolute or relative path; a body file
  that is missing, unreadable, not a regular file (for example a FIFO) or
  larger than 256 KiB; a body file that an earlier command in the same shell
  call writes or references by name or glob, or that inline code
  (`python -c`, `node -e`/`-p`/`--eval`/`--print`) might write (the gate
  reads the file before the call runs, so write it in a separate tool call);
  and a relative body file after an earlier `cd` the gate cannot follow (see
  "Gate `cd` tracking" below). An earlier word names the body file when its
  last path component, alone or after a `name=` prefix (`of=pr.md`), is the
  file's basename, so `git add docs/release-notes.md` or
  `git push -u origin fix/pr-gate` no longer blocks a `notes.md` or `pr` body
  file; a redirection target (`>pr.md`, `2>pr.md`) is a word of its own. A
  word with blanks or shell syntax (`eval "cp a pr.md"`) or starting with
  `-` (`-opr.md`, `--output=pr.md`) names it when it contains the basename
  anywhere, or holds a glob whose last component matches it. A glob word
  (`*`, `?`, `[...]`, also after a `name=` prefix) names it when its last
  component matches the basename and its directory, resolved against the
  directory of that earlier command, is the body file's directory (the same
  path, or the same existing directory), so `git add docs/*.md` no longer
  blocks a body file outside `docs/`. A glob also names it when its
  directory does not exist yet (the same call may create it, for example as
  a symlink) or cannot be compared (it holds a glob, a `\` or a leading `~`, or
  it is relative and follows a `cd` the gate cannot follow) or when its last
  component or the basename is longer than 255 characters. A literal
  `cd DIR` earlier in the call is followed, including `cd DIR || exit 1`. A PowerShell body built with `` `n ``
  escapes is not decoded; the deny reason says to use a here-string or
  `--body-file`. A command that only mentions `gh pr create|new|edit` as
  data passes: a `#` comment, or a data command (`echo`, `printf`, `grep`,
  `egrep`, `fgrep`; `rg` without `--pre`; `awk` without `system`, `getline`,
  `|` or `>`; `sed -n` with one plain `/RE/p` or `s/…/…/` script;
  `git commit|log|grep|show` without `-c`, `--ext-diff`, `--textconv` or
  `git grep -O`; a non-publishing `gh` command other than `gh alias`,
  `gh codespace` or `gh extension`; PowerShell `echo` only without an
  `-OutVariable`-style parameter; `printf` only without `-v`) that sits
  outside `( ... )`, has no `$(` or backtick, has no `VAR=x` assignment
  mentioning the command, is in a call with no bash `exec` output redirection
  and no `LESSOPEN`, `LESSCLOSE`, `PAGER`, `EDITOR`, `VISUAL` or
  `EXTERNAL_DIFF` text, and sends its output only to files or to pure filter
  stages (`grep`, `rg`, `wc`, `head`, `tail`, `sort`, `uniq`, `cat`, none
  with `--pre`, `--compress-program` or an abbreviation of it, `$(`, a
  backtick or braces). Any
  other mention outside a parsed invocation (for example inside `eval`,
  `iex`, `cmd /c`, `ssh` or a quote left open, or data piped into a shell)
  is denied; the reason suggests `git commit -F FILE` or `grep -f FILE`.
  Other shell commands, including `gh pr ready`, are unaffected. The hook first checks for a working Python 3.8
  or later (`python3`/`python`, or `python`/`py` on PowerShell); when none
  runs (for example the Windows Store `python` alias or the macOS Command
  Line Tools stub) or only an older Python is found, it lets every call
  through instead of failing every tool call closed.
  Other agent runners do not load the hook.
- **Scrub tokens saved by the old gh-issues instructions.** Earlier versions
  of `.claude/skills/gh-issues/SKILL.md` wrote the token into a remote URL
  (`https://x-access-token:<token>@github.com/...`), which git saved in
  `.git/config`, and cleared the global credential helper. In every clone
  where that skill ran, list the remotes whose URL embeds userinfo (a user,
  a token or both) without printing the token:

  ```
  git remote -v | grep -Ei '^[^[:space:]]+[[:space:]]+https?://[^/@]*@' | cut -f1 | sort -u
  ```

  Then remove the `userinfo@` part from every such URL and push URL, keeping
  each value's scheme, host and path (a remote with several URL values keeps
  all of them; only the config key is printed):

  ```
  for r in $(git remote); do for k in url pushurl; do
    key=remote.$r.$k
    vals=$(git config --get-all "$key" 2>/dev/null) || continue
    printf '%s\n' "$vals" | grep -Eq '^[Hh][Tt][Tt][Pp][Ss]?://[^/@]*@' || continue
    git config --unset-all "$key"
    printf '%s\n' "$vals" | sed -E 's#^([Hh][Tt][Tt][Pp][Ss]?://)[^/@]*@#\1#' | while IFS= read -r v; do git config --add "$key" "$v"; done
    echo "$key: removed userinfo (user or token) from the URL (host and path kept)"
  done; done
  ```

  If
  `git config --global credential.helper` is now empty, restore the helper you
  used before. Treat any token that was saved this way as exposed and rotate
  it.
- Trace artifacts an earlier issue-tracer agent run wrote under
  `.claude/issue-traces/` are not ignored and still show as untracked. Move
  them under `.agents/issue-traces/` or delete them.

## Known caveats

- **Copilot shell sessions can outlive one tool call.** The gate resolves a
  relative `--body-file` against the event `cwd` and follows a literal `cd`
  earlier in the same command. If an earlier tool call ran `cd` in a
  persistent Copilot shell session, gh runs somewhere else and may read a
  different file than the gate did. Pass an absolute `--body-file` path, or
  an inline body, after changing directory in an earlier call.
- **The heading check approximates CommonMark.** Headings that appear only
  inside an HTML comment block (one that starts a line) or a fenced code
  block do not count. It does not parse CommonMark fully, so a heading inside
  a raw-HTML block (`<pre>`, `<details>`) still counts; a code fence inside a
  list item that was opened on an indented line without its own list marker
  (for example `- Example:`, a blank line, then an indented fence) is treated
  as a top-level fence, so if it is left unclosed it hides the rest of the
  body; an HTML comment block inside a list item is treated the same way;
  and a code fence inside an HTML comment can hide later headings. Most of
  these cases deny a body that GitHub renders correctly, with the
  missing-section reason. A few (a fence inside an HTML comment or a
  raw-HTML block, or the indented list-item fence above) can instead let a
  heading that GitHub shows as code count, as every heading did before.
- **`/unswarm` lasts until `/swarm`.** The gitignored
  `.claude/session/swarm-off` file stays in the clone, so swarm mode stays
  off in later sessions too until `/swarm` deletes it.

- **Gate heredoc support is limited to two shapes.** A body passed as
  `--body "$(cat <<'EOF' ... EOF)"` (the ship recipe; blanks between `<<` or
  `<<-` and the delimiter, as in `cat << 'EOF'`, are accepted like bash
  accepts them) is read literally, and a `cat`/`tee` heredoc (blanks before
  its delimiter accepted too) whose output is not piped or sent to a process
  substitution is skipped to its exact terminator when every heredoc pending
  on that line is such data, the command sits at paren depth 0 (not inside
  `( )`, `$( )`, `<( )` or `>( )`), outside any `{` (function bodies
  included), `if`, `while`, `until`, `for`, `select` or `case` and any
  backtick span, and the call has no bash `exec` with an output redirection
  (an unquoted delimiter whose lines hold `$(` or a backtick is scanned).
  Any other whole-body `$(...)` or backtick substitution is denied as a
  command substitution; a substitution mixed with literal text is checked as
  written.
- **Gate flag parsing follows gh 2.89.0.** Values of gh's value flags
  (`--title`, `--label`, `--base`, `-R` and the rest) are skipped, combined
  boolean shorthands such as `-db VALUE` set the body, `--remove-milestone`
  takes no value, a body flag with no value is denied, and `--` ends the
  flags (a body flag after it is positional, which gh rejects). Headings must
  start in column 0 (maintainer decision: indented headings stay denied).
- **Gate `cd` tracking.** In bash a `cd` inside `( ... )` is undone at the
  `)`; PowerShell parentheses do not scope the location. Bash `cd` options
  (`-P`, `-L`, `-e`, `-@`, `--`) are skipped, and `sl` is a `cd` only in
  PowerShell. `cd DIR || exit|return|true|:` is followed. A `cd` the gate
  cannot follow (`$VAR`, `~`, `-`, `popd`, not the first word of its
  command, after `&&`, `||`, `|` or `&`, before `|`, `&` or any other `||`,
  in PowerShell with a `-` argument other than `-Path`/`-LiteralPath`, or
  before a stray or `case` `)`) makes a later relative body file
  unresolvable, and the call is denied. `false && cd sub` is therefore
  denied rather than assumed to run.
- **Gate non-goals (maintainer decision).** The gate guards an honest agent
  that forgets the sections, not a deliberate bypass: an agent that can
  bypass it can also edit it. Not gated: `gh api` calls that create or edit
  pull requests, `pwsh -EncodedCommand`, gh reached through `$IFS`, a
  variable, an alias or a shell function, scripts run from files (including
  a file or FIFO that another command of the same call executes), commands
  started from `python` subprocesses, PowerShell block comments (only a `#>`
  on the comment's own line is noticed) and smart quotes, and a body file
  replaced between the gate's check and the gh run (FIFO or other race). A
  call that mentions gh is denied outright as soon as the scanner finds its
  1001st command, before any command is gated. The hook lets the call through when
  `scripts/copilot-pr-publication-gate.py` is missing from its working
  directory.

## Tests

- The runner-specific skills (gh-issues, ship, autonomous-loops) stay in their
  `.claude` tree (AC12, `backend/tests/test_skill_tree_collapse.py`).
- `backend/tests/test_j07_workflow_skill_drift.py` has one test per
  AC1–AC11. AC3 scans every `*.md` under `.claude/skills/ship/`, not just
  SKILL.md. Further tests pin the gh-issues token handling (every token read
  is guarded by `[ -n "$GH_TOKEN" ] ||`, no `export GH_TOKEN=$(` or `node`
  token read remains, both push helpers are scoped to `https://github.com`,
  and the Phase 1 `origin` read is redacted), run the preflight scrub block
  with `bash` against a scratch repository holding fake tokens (no token is
  printed or left in `.git/config`, and every URL keeps its host and path),
  check `/unswarm`/`/swarm` off-switch verbs, that ship names no `feat/`
  branch, and that the issue-tracer PR template publishes no `# ` heading.
  Apart from that scratch repository, the tests only read files and run
  read-only git commands (`ls-files`, `check-ignore`). AC13 is covered by
  `backend/tests/test_copilot_pr_publication_gate.py`. No live Copilot client run
  was performed; AC13 is closed on replayed hook events (maintainer decision).
