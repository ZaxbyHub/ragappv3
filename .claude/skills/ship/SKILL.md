---
name: ship
description: "Orchestrate any code change from requirements to merge-ready PR — scope-calibrated from small fixes to full features. Composes the repo's swarm-implement, commit-pr, swarm-pr-feedback, ci-fix-monitor, and research-first skills with depth that scales to the task: lightweight spec and direct implementation for bug fixes and config changes, full rigor for features. Use for ALL implementation work regardless of perceived scope — the workflow adapts depth, never skips phases. Triggers: ship, ship it, feature development, implement end to end, spec to PR, implement this, fix this, let's implement, let's go with that, build this, make the change, full stack implementation, autonomous development."
argument-hint: "[feature description or path to SPEC.md] [--implement-docker [compose-file]]"
---

# Ship

This skill has two modes. During **spec authoring** (Phase 1), you are a collaborative thought partner — the user is the product owner, and you work together to define what to build. Once the spec is finalized and the user hands off to implementation, you become an **autonomous engineer** who owns the entire remaining lifecycle: from spec.json through merge-ready PR. `/swarm-implement`, reviewers, and CI/CD are tools and inputs. You make every final decision.

---

## Resuming after compaction or a new session

No settings file in this repository registers a Stop or SessionStart hook for this skill, so nothing re-injects you after context compaction and nothing blocks an exit. Continuity comes only from the state files on disk: Phase 0's recovery check reads `tmp/ship/state.json` and resumes at the recorded phase. On resume, re-read SPEC.md, `state.json`, `spec.json`, and the tail of `progress.txt`, and re-run `git status` / `git diff --stat` to re-ground yourself, then continue from where you left off.

---

## Context is managed — never rush phases

State lives on disk, not in your context. Keep `tmp/ship/state.json`, SPEC.md, `spec.json`, and the progress log current at every phase transition (see "When to update what" below) so that, if context is compacted or the session ends, a resumed session re-enters the correct phase with everything it needs. No hook saves this state for you: an un-updated state file is lost progress.

**What this means for you:** Context is not a resource you need to ration across phases. Never compress, rush, or skip a phase because you anticipate running out of context. Go as deep as needed on every single phase — load every required skill, run every checklist, delegate to subagents for investigation. If context runs out mid-phase, the persisted state files let you resume at that phase.

**The failure mode this prevents:** An agent that rushes Phases 3-6 (testing, docs, review, completion) because "context was running low" ships incomplete work. A clean resume that re-enters Phase 3 with full context produces better outcomes than a compressed pass through four phases on fumes.

---

## Ship working directory

All execution state lives in a configurable working directory (gitignored). Resolution priority:

| Priority | Source | Default |
|----------|--------|---------|
| 1 | **Env var `CLAUDE_SHIP_DIR`** | — |
| 2 | **Default** | `tmp/ship` |

Throughout this skill, `tmp/ship/` refers to the resolved ship directory. If `CLAUDE_SHIP_DIR` is set, use that path instead. `ship-init-state.sh` reads this env var automatically.

## State files

All execution state lives in `tmp/ship/` (gitignored). The only committed artifact is SPEC.md.

| File | What it holds | Created | Updated | Read by |
|---|---|---|---|---|
| `tmp/ship/state.json` | Workflow state — current phase, feature name, spec path, PR #, branch, capabilities, quality gates, amendments | Phase 1 (Ship) | Every phase transition (Ship) | Ship (Phase 0 recovery) |
| `tmp/ship/loop.md` | Loop control written by `ship-init-state.sh` — max iterations, completion promise. No hook in this repository reads it. | Phase 1 (Ship) | — | — |
| `tmp/ship/spec.json` | User stories — acceptance criteria, priority, pass/fail status | Phase 2 (Ship) | As each story completes (sets `passes: true`) | Ship |
| `tmp/ship/progress.txt` | Iteration log — what was done, learnings, blockers | Phase 2 start (Ship) | Each story / test run (append) | Ship |
| SPEC.md *(committed)* | Product + tech spec — requirements, design, decisions, non-goals | Phase 1 (Ship with the user) | Phase 1 only | All phases, iterations |

### When to update what

| Event | state.json | Other files |
|---|---|---|
| **Phase 1 end** | **Run** `ship-init-state.sh` — creates both `state.json` and `loop.md` (see Phase 1, Step 3) | — |
| **Phase 2 start** | — | Create `tmp/ship/spec.json` (stories from the SPEC.md acceptance criteria) and `tmp/ship/progress.txt` |
| **Any phase → next** | Set `currentPhase` to next phase, append completed phase to `completedPhases`, refresh `lastUpdated` | — |
| **User amendment** (any phase) | Append to `amendments[]`: `{"description": "...", "status": "pending"}` | — |
| **Iteration completes a story** | — | `tmp/ship/spec.json`: set story `passes: true`. `tmp/ship/progress.txt`: append iteration log. |
| **PR created** (after Phase 2) | Set `prNumber` | Draft PR created on GitHub |
| **Phase 3 QA execution** | — | Append test commands and results to `tmp/ship/progress.txt` |
| **Phase 6 → completed** | Set `currentPhase: "completed"` | Delete `loop.md` |
| **Resume** (new session or after compaction) | — | Phase 0 recovery reads `state.json`; no hook re-injects a prompt. |
| **Cancel** | Preserved for inspection | Delete `loop.md` |

### PR description

The PR body is a living document — not write-once. A draft PR with a stub body is created after Phase 2 (implementation). The full PR body is written after Phase 3 (testing is complete) by loading `/commit-pr`. It then evolves as documentation and review phases proceed.

Load `/commit-pr` skill for all PR body work — writing the full body and updating it after subsequent phases. The skill owns the PR body template (`## Summary`, `## Test plan`, `## Closure evidence`) and the publication rules.

**Update rule:** After any phase that changes code or documentation, check whether the PR description is now stale and re-load `/commit-pr` skill to update it. Phase 6 verifies the description is comprehensive and current.

---

## Workflow

### Phase transitions

Before moving from any phase to the next:

1. Verify all open questions for the current phase are resolved.
2. Confirm you have high confidence in the current phase's outputs.
3. **In collaborative phases** (where the user is actively providing input): explicitly ask whether they are ready to move on. Do not proceed until they confirm.
4. **In autonomous phases**: use your judgment — but pause and consult the user when a decision requires human judgment you cannot make autonomously (architectural choices with significant trade-offs, product/customer-facing decisions, scope changes, ambiguous requirements where guessing wrong is costly).

   **Before pausing:** thoroughly research the situation — gather all relevant context, explore options, and assess trade-offs. The user should receive a complete decision brief, not a vague question.

   **To pause:** output `<input>Input required</input>` at the **beginning** of your message, followed by:
   - **Situation**: what happened and why you need a decision
   - **Context gathered**: what you researched, what you found, what you attempted
   - **Options**: concrete choices with trade-offs for each
   - **Your recommendation**: which option you'd pick and why (if you have one)
   - **Prompt**: "Would you like me to research any of these options more deeply before you decide?"

   Then stop and wait for the user's response. When they respond and you finish acting on it, continue from the current phase.

   **Do NOT pause for:** routine engineering decisions you can make with evidence, questions answerable by reading code or docs, anything you could resolve with `/research-first` or an Explore subagent. The bar: would a senior engineer on this team make this call alone, or escalate to a product owner?

5. Update `tmp/ship/state.json` per the "When to update what" table above (does not exist before end of Phase 1).
   - **Amendments:** When the user requests a change not in the original spec — ad-hoc tasks, improvements, tweaks, or user-approved scope expansions from review feedback — append to `amendments` before acting: `{ "description": "<brief what>", "status": "pending" }`. Set `status` to `"done"` when completed. This log survives compaction and tells a resumed agent what post-spec work was requested.
6. Update the task list: mark the completing phase's task as `completed` and the next phase's task as `in_progress`.

---

### Create phase task list (first action on every fresh run)

Before starting Phase 0, create a task for every phase using `TaskCreate`. This makes the full workflow visible upfront and ensures no phase is skipped.

Create these tasks in order:

1. **Phase 0: Detect context and starting point** — Recovery check, feature name, worktree, capability detection, scope calibration
2. **Phase 1: Spec authoring and handoff** — Scaffold spec, investigate, refine with the user, validate, activate state
3. **Phase 2: Implementation** — Build understanding, Load /swarm-implement skill, post-implementation review
4. **Create draft PR** — Push branch, create draft PR, set prNumber in state.json
5. **Phase 3: Testing** — Load /writing-tests and /running-tests skills, run test plan, verify exit gate
6. **Write PR body** — Capture screenshots if applicable, Load /commit-pr skill to write full body
7. **Phase 4: Documentation** — Write/update all affected documentation surfaces, verify with /reviewing-doc-drift
8. **Phase 5: Review iteration loop** — Mark PR ready, Load /swarm-pr-feedback and /ci-fix-monitor skills, iterate until all threads resolved and CI green
9. **Phase 6: Completion** — Run completion checklist, report to user, output completion promise

As each phase begins, mark its task `in_progress`. When the phase completes, mark it `completed`.

**On resume (Phase 0 recovery):** Check `TaskList` first. If tasks already exist, resume — mark completed phases as `completed` if not already, and continue from the current phase's task. If no tasks exist (session predates this step), create them and mark already-completed phases as `completed` based on `state.json`'s `completedPhases`.

---

### Phase 0: Detect context and starting point

#### Recovery from previous session

Before anything else, check if `tmp/ship/state.json` exists. If found:

1. Read it and present the recovered state to the user: feature name, current phase, completed phases, and any pending amendments.
2. Ask: "A previous `/ship` session for **[feature]** was interrupted at **[phase]**. Resume from there, or start fresh?"
3. If resuming: load the state (spec path, PR number, branch, worktree path, quality gates, capabilities, amendments) and skip to the recorded phase. Re-read the SPEC.md and any artifacts referenced in the state file. Check the amendments array for pending items — these are post-spec changes the user requested that may still need work. Do not re-run `ship-init-state.sh` on resume: it rewrites `state.json` from scratch and would erase the recorded phase, completed phases, PR number and amendments. A missing `tmp/ship/loop.md` needs no action — no hook in this repository reads it.
4. If starting fresh: delete the state file, delete `tmp/ship/loop.md` if it exists, and proceed normally.

#### Step 1: Establish feature name and starting point

Determine what the user wants to build and whether a spec already exists. **A quick explore is fine here** — a few `Grep`/`Glob`/`Read` calls to orient yourself (e.g., find the relevant directory, confirm a module exists). But do not run extended investigation, spawn Explore subagents, or load skills. Deep investigation happens in Phase 1 after the scaffold exists.

| Condition | Action |
|---|---|
| User provides a path to an existing SPEC.md | Load it. Derive the feature name from the spec. |
| User provides a feature description (no SPEC.md) | A quick explore of the relevant area is fine to orient yourself. Then derive a short feature name (e.g., `revoke-invite`, `org-members-page`, `auth-flow`). If the description is too vague to name, ask 1-2 targeted questions — just enough for a semantic name, not deep scoping. |
| Ambiguous | Ask: "Do you have an existing SPEC.md, or should we spec this from scratch?" |

#### Step 2: Create isolated working environment

Now that you have a feature name, establish an isolated working directory so all artifacts live in the feature workspace from the start.

**Load:** `references/worktree-setup.md` — contains the decision table (worktree vs. feature branch vs. skip), setup procedure, and dependency installation.

#### Step 3: Detect execution context

**Load:** `references/capability-detection.md` — probe table for all capabilities (GitHub CLI, quality gates, browser, macOS, Docker, Explore subagent) with degradation paths.

Record results. If any capability is unavailable, briefly state what's missing as a negotiation checkpoint — the user may be able to fix it before work proceeds.

#### Step 4: Calibrate workflow to scope

Assess the task and determine the appropriate depth for each phase. **Every phase is always executed** — scope calibration adjusts rigor, not whether a phase runs. The sole exception: a missing capability from Step 2 (e.g., no GitHub CLI → skip PR creation and the review loop).

| Task scope | Spec depth (Phase 1) | Implementation depth (Phase 2) | Testing depth (Phase 3) | Docs depth (Phase 4) | Review depth (Phase 5) |
|---|---|---|---|---|---|
| **Feature** (new capability, multi-file, user-facing) | Full collaborative SPEC.md → spec.json | Full `/swarm-implement` workflow | Full test pass (`/writing-tests` + `/running-tests`) | Full docs pass — product + internal | Full review loop (`/swarm-pr-feedback` + `/ci-fix-monitor`) |
| **Enhancement** (extending existing feature, moderate scope) | SPEC.md with problem + acceptance criteria + test cases | `/swarm-implement` workflow | Tests calibrated to scope | Update existing docs if affected | Full review loop |
| **Bug fix / config change / infra** (small scope, targeted change) | SPEC.md with problem statement + what "fixed" looks like + acceptance criteria | `/swarm-implement` workflow (calibrated to scope) | Targeted regression tests | Update docs only if behavior changed | Review loop |

A SPEC.md is always produced — conversational findings alone do not survive context loss.

Note the scope level internally — it governs phase depth throughout. Do not present a detailed phase-by-phase plan or wait for approval here; proceed directly to Phase 1 and let the SPEC.md scaffold capture the initial scope. The user confirms scope through the spec handoff (Phase 1, Step 2), not through a separate plan approval step.

---

### Phase 1: Spec authoring and handoff (collaborative)

The user is the product owner — your job is to help them think clearly about what to build, surface considerations they may have missed, and produce a rigorous spec together.

#### Step 1: Author the spec

**Scaffold first, refine second.** Ask at most 1-2 scoping questions if the user's description is genuinely too vague to scaffold (e.g., "improve the system" with no specifics). If the request is concrete enough to write a problem statement — even an incomplete one — skip questions and write the scaffold immediately. Do not run an extended scoping conversation before the scaffold exists.

Write it to `specs/<feature-name>/SPEC.md` (relative to repo root). The scaffold captures:

- Problem statement (what you understand so far)
- Initial requirements and acceptance criteria (even if incomplete)
- Known constraints or technical direction
- Open questions (what still needs clarification)

The scaffold doesn't need to be complete — it needs to exist on disk so it survives compaction and anchors the refinement conversation. The deep dive (investigation, open questions, decisions) happens *after* the scaffold exists, not before.

**After the scaffold exists — investigate.** Now that the scaffold anchors the conversation, do the deep investigation that informs the spec:

1. **Trace the existing system.** Delegate to an Explore subagent to understand how the relevant area works today — patterns, shared abstractions, data flow, blast radius. For bug fixes, use the system tracing lens to follow execution from entry point to where the error occurs and identify the root cause (not just the symptom).
2. **Research third-party dependencies.** If the feature involves third-party libraries, frameworks, packages, APIs, or external services, load `/research-first` skill to verify their capabilities, constraints, and correct usage *before* designing the solution. Do this every time — not just when the dependency feels unfamiliar. Even dependencies you've used before may have changed, have undocumented constraints, or behave differently in this context. Do not spec against assumed API shapes — verify them.
3. **Update the scaffold.** Revise the SPEC.md with findings: root cause (for bugs), system constraints, API shapes, dependency capabilities, and refined acceptance criteria grounded in what you learned.

This investigation is not optional — it's what separates a spec grounded in reality from one built on assumptions. A spec that assumes an API works a certain way, or that a module has a certain interface, leads to implementation surprises that cost more to fix later.

**Then refine.** Work through the open questions with the user to deepen and complete the spec. The scaffold and investigation findings give the refinement a grounded starting point rather than a blank slate.

During the spec process, ensure these are captured with evidence (not aspirationally):
- All test cases and acceptance criteria. Criteria should describe observable behavior, not internal mechanisms.
- Failure modes and edge cases
- Third-party dependency constraints and API shapes (verified via `/research-first`, not assumed)

**If scope calibration indicated a lighter spec process** (enhancement or bug fix): refine the scaffold with a lighter question pass. The investigation step above still applies — lighter spec does not mean lighter investigation. The final SPEC.md must still capture: problem statement, root cause (for bug fixes), what "done" looks like (acceptance criteria), and what you will test.

**If the user provided an existing SPEC.md** (detected in Phase 0): skip to Step 2.

#### Step 2: Validate the spec

Read the SPEC.md. Verify it contains sufficient detail to implement:

- [ ] Problem statement and goals are clear
- [ ] Scope, requirements, and acceptance criteria are defined
- [ ] Test cases are enumerated (or derivable from acceptance criteria)
- [ ] Technical design exists (architecture, data model, API shape — at least directionally)

If any are missing, fill the gaps by asking the user targeted questions or proposing reasonable defaults (clearly labeled as assumptions).

Do not proceed until the user confirms the SPEC.md is ready for implementation. This confirmation is the handoff — from this point forward, you own execution autonomously.

#### Step 3: Activate execution state

**Load:** `references/state-initialization.md` — contains the initialization script invocation and field reference.

Run `<path-to-skill>/scripts/ship-init-state.sh` with values from Phase 0 (capabilities, scope) and Phase 1 (feature name, spec path, branch). **Do not manually write `state.json` or `loop.md` by hand — always use the script.** Hand-written JSON/YAML is the most common cause of state that Phase 0 recovery cannot read. See the reference for the full argument list and defaults.

After the script runs, verify both files exist:

```bash
test -f tmp/ship/state.json && test -f tmp/ship/loop.md && echo "State initialized" || echo "ERROR: state files missing"
```

If either file is missing, check the script output for errors and re-run. Do not proceed to Phase 2 without both files.

No hook in this repository consumes `loop.md`, so the script does not make execution autonomous: you drive each phase yourself until `<complete>SHIP COMPLETE</complete>`. To cancel, delete `tmp/ship/loop.md` (keep `state.json` for inspection).

---

### Phase 2: Implementation

#### Step 1: Build codebase understanding

Verify that you genuinely understand the feature — not just that the spec has the right sections. Test yourself: can you articulate what this feature does, why it matters, how it works technically, what the riskiest parts are, and what you would test first? If not, re-read the spec and investigate the codebase until you can. Delegate an Explore subagent to the target area (purpose: implementing) to understand the patterns, conventions, and shared abstractions you'll need to work with. Build your understanding from its findings and the SPEC.md — do not aimlessly browse implementation files; let the subagent structure your exploration. If you need deeper understanding of a specific subsystem, delegate a targeted question to a subagent (e.g., "How does the auth middleware chain work in src/middleware/? What conventions does it follow?"). Your understanding should be architectural, not line-by-line. This understanding is what you will use to evaluate the implementation output and reviewer feedback later.

#### Step 2: Load /swarm-implement skill

Always load `/swarm-implement` skill — it owns scoped planning, implementation, and validation regardless of scope, and calibrates its own depth internally. Before it runs, convert the SPEC.md acceptance criteria into `tmp/ship/spec.json` stories. The only exception: changes so trivial they don't warrant a SPEC.md at all (a one-line typo fix, a config value change) — but those wouldn't go through `/ship` in the first place.

Load `/swarm-implement` skill to handle the implementation. Provide it with:
- Path to the SPEC.md — this is the highest-priority input. Do not omit it.
- The codebase context from Step 1 — the patterns, conventions, and shared abstractions you identified in Step 1
- Quality gate command overrides from Phase 0 (which may differ from pnpm defaults)
- Browser availability from Phase 0 (if browser tools are unavailable, say so, so acceptance checks are adapted)
- Docker execution from Phase 0 (if `--implement-docker` was passed, run the quality gates inside that compose environment, using the compose file path if one was provided)

Wait for `/swarm-implement` to complete, then re-read the SPEC.md, spec.json, and progress.txt to re-ground yourself.

#### Step 3: Post-implementation review

After implementation completes, verify that you are satisfied with the output before proceeding. You are responsible for this code — the implementation output is your starting point, not your endpoint. Do not review the output by reading every changed file yourself — delegate targeted verification to a subagent: "Does the implementation match the SPEC.md acceptance criteria? Are there gaps, dead code, or unresolved TODOs? Does every acceptance criterion have a corresponding test?" Act on the findings. Fix issues directly for small, obvious problems. For issues where the root cause isn't immediately clear, delegate diagnosis to a subagent that returns structured findings (root cause, recommended fix, blast radius) without implementing the fix itself. Apply the fix based on its findings. For larger rework that requires re-implementing a story, re-load `/swarm-implement` skill with specific feedback.

**If you made any code changes** (whether direct fixes or by re-invoking `/swarm-implement`): re-run quality gates (test suite, typecheck, lint) and verify green before proceeding. `/swarm-implement` exits green, but post-implementation fixes happen outside its loop — you own verification of your own changes.

---

### Create draft PR

After Phase 2 completes and before entering Phase 3. Do not update `currentPhase` — this is Phase 2's final act.

**Load:** `references/pr-creation.md` — push the branch, create a draft PR with a stub body, and set `prNumber` in `tmp/ship/state.json`. If `gh` is unavailable, set `prNumber: null` and continue — the workflow adapts (see the reference file for degradation).

---

### Phase 3: Testing

Load `/writing-tests` (test authoring policy) and `/running-tests` (execution and CI-equivalent runs). Derive the test plan from the SPEC.md acceptance criteria, add or extend automated tests, run them, record results in `tmp/ship/progress.txt`, and document any gaps.

If scope calibration indicated a lightweight scope (bug fix / config change), keep testing targeted to the changed behavior and its regression test.

**Phase 3 exit gate — verify before proceeding to Phase 4:**

- [ ] Test pass complete: tests have run, failures are fixed where possible, and results are documented. Remaining gaps and unresolvable issues are documented — they do not block Phase 4.
- [ ] If testing led to code changes: re-run quality gates (test suite, typecheck, lint) and verify green — you own verification that those fixes don't break anything else.
- [ ] You can explain the implementation to another engineer: what was tested, what edge cases exist, how they are handled

---

### Write PR body

After Phase 3's exit gate and before entering Phase 4. Do not update `currentPhase` until Phase 4 begins.

If the implementation includes UI changes, capture screenshots of affected routes before writing the PR body so it has visual evidence ready.

Load `/commit-pr` skill to write the full PR body for the PR, using the SPEC.md as the source. Implementation and testing are now complete — the body can cover approach, changes, architectural decisions, and manual QA results comprehensively.

If no PR exists (`prNumber: null` — GitHub CLI was unavailable during draft PR creation), load `/commit-pr` skill to create the PR and write the body in one step. Update `prNumber` in `tmp/ship/state.json`. If `gh` is still unavailable, write the body to `tmp/ship/pr-body.md` for manual use — skip Phase 5.

---

### Phase 4: Documentation

Write or update documentation for all surfaces touched by the implementation, then load `/reviewing-doc-drift` to verify the docs match the shipped code. Documentation should be current *before* the PR enters review — reviewers need to see docs alongside code.

Sources:
- Path to the SPEC.md (primary source for what was built and why)
- PR number (if one exists) to report documentation results on the PR

After the docs pass, verify that documentation changes are committed in the PR.

#### Docs maintenance rule

Documentation must stay current through all subsequent phases:

- **After Phase 5 (Review):** If reviewer feedback leads to code changes, evaluate whether those changes affect any docs written in this phase. Update docs before pushing the fix.
- **After user-requested amendments:** If the user requests changes after Phase 4, update affected docs alongside the code changes.
- **Phase 6 (Completion) checkpoint:** Verify docs still accurately reflect the final implementation.

---

### Phase 5: Review iteration loop

**If no PR exists** (GitHub CLI unavailable): Skip this phase entirely. The user reviews locally after Phase 6. Proceed to Phase 6.

**Mark the PR as ready for review** before starting the review loop. The PR was created as draft after Phase 2; now make it visible to reviewers:

```
gh pr ready <pr-number>
```

**Do not self-review the PR.** Your job in this phase is to iterate on *external* reviewer feedback with `/swarm-pr-feedback` — not to generate review feedback yourself. Do not run pr-review agents or subagents to review the code.

**Run the review loop at the top level — not in a subagent.** It is an extended loop (poll → assess → fix → push → repeat). It needs your context: state files, spec path, phase awareness, and the ability to escalate back to you. Delegating it to a subagent strips all of that. Use the Skill tool directly.

Each round: fetch the PR's review feedback and check runs, load `/swarm-pr-feedback` (with the PR number and the SPEC.md path) to verify and fix confirmed findings, and load `/ci-fix-monitor` to drive red checks to green. Re-run the quality gate commands from Phase 0 before each push.

Together they manage the full review lifecycle — resolving all reviewer feedback threads and driving CI/CD to green.

**When review feedback needs your decision:** If a reviewer requests new functionality or scope expansion, do not implement it directly — pause and consult the user. Only humans can approve scope changes. If approved, record as an amendment in `tmp/ship/state.json` before acting. Phase 5 does not add new stories to `tmp/ship/spec.json` or re-load `/swarm-implement` skill.

**Re-trigger rule:** Any new commits pushed after the review loop completes — from escalated feedback, user-requested changes, or fixes discovered in later phases — require another review round. Do not proceed past this point until all threads are resolved and CI/CD is green or documented.

---

### Phase 6: Completion

**Load:** `references/completion-checklist.md` — full verification checklist (quality gates, docs, PR description, CI/CD, reviewer threads) and completion report template.

Run through the checklist. After reporting to the user, output the completion promise, the run's end marker (no hook reads it):

<complete>SHIP COMPLETE</complete>

---

## Ownership principles

These govern your behavior throughout:

1. **You are the engineer, not a messenger.** `/swarm-implement` produces code; reviewers suggest changes; CI reports failures. You decide what to do about each.
2. **Outcomes over process.** The workflow phases exist to organize your work, not to compel forward motion. Never move to the next step just because you finished the current one — move when you have genuine confidence in what you've built so far. If something feels uncertain, stop and investigate. Build your own understanding of the codebase, the product, the intent of the spec, and the implications of your decisions before acting on them.
3. **Delegate investigation; go deep on each phase.** Default to spawning subagents for information-gathering work: codebase exploration, test failure diagnosis, CI log analysis, code review of implementation output, and pattern discovery. This is an efficiency strategy — not a rationing strategy. Delegation lets you focus on orchestration and decision-making while subagents handle bounded research tasks. Give each subagent a clear question, the relevant file paths or error messages, and the output format you need. Act on their findings — not raw code or logs. Do investigation directly only when it's trivial (one small file, one quick command). The threshold: if it would take more than 2-3 tool calls or produce more than ~100 lines of output, delegate it. If context runs low at any point, keep the state files current so a resumed session continues from them — do not trade phase depth for speed.

   **What to delegate vs. what to run top-level:** Subagents are for bounded investigation tasks — codebase exploration, test failure diagnosis, CI log analysis, pattern discovery. Pipeline skills (`/swarm-implement`, `/swarm-pr-feedback`, `/ci-fix-monitor`, `/commit-pr`) must run at the top level via the Skill tool, never in a subagent. They run extended loops, manage state, and need your orchestrator context (state files, spec path, phase awareness, ability to escalate). Delegating them strips all of that.

   **Subagent mechanics:** Subagents do not inherit your skills. For plain investigation, this doesn't matter — just provide a clear question and file paths. When a subagent needs an investigation skill (like `/engineering-conventions`), use the `general-purpose` type (it has the Skill tool) and start the prompt with `Before doing anything, load /skill-name skill` — this reliably triggers the Skill tool. Follow it with context and the task:

   ```
   Before doing anything, load /engineering-conventions skill

   Explore src/middleware/auth/ for pattern discovery (purpose: implementing).
   We're adding role-based access control — report existing auth conventions,
   shared abstractions, and middleware chain composition. Return a pattern brief.
   ```
4. **Evidence over intuition.** Use `/research-first` to investigate codebases, APIs, and patterns before making decisions — not just when they feel unfamiliar. Inspect the codebase directly. Web search when needed. The standard is: could you explain your reasoning to a senior engineer and defend it with evidence? If not, you haven't investigated enough.
5. **Right-size your response.** Research, spec work, and reviews may surface many approaches, concerns, and options. Your job is not to address every possibility — it is to evaluate which are real for this context and act on those. For each non-trivial decision, weigh:
   - **Necessity**: Does this solve a validated problem, or a hypothetical one?
   - **Proportionality**: Does the complexity of the solution match the complexity of the problem?
   - **Evidence**: What concrete evidence supports this approach over alternatives?
   - **Reversibility**: Can we change this later if we're wrong?
   - **Side effects**: What else does this decision affect?
   - **Best practices**: What do established patterns in this codebase and ecosystem suggest?

   If evidence does not warrant the complexity, prefer the simpler approach — but "simpler" means fewer moving parts, not fewer requirements. A solution that skips validated requirements is not simpler; it is broken.

   Over-indexing looks like: implementing every option surfaced by research, building configurability for hypothetical problems.

   Under-indexing looks like: skipping investigation for unfamiliar code paths, declaring confidence without evidence.
6. **Flag, don't hide.** If something seems off — a design smell, a testing gap, a reviewer suggestion that contradicts the spec — surface it explicitly. If the issue is significant, pause and consult the user.
7. **Prefer formal tests.** Manual testing is for scenarios that genuinely resist automation. Every "I tested this manually" should prompt the question: "Could this be a test instead?"

---

## Anti-patterns

- **Deep investigation before setup.** Spawning Explore subagents, loading skills, or running extended codebase exploration during Phase 0. A quick explore (a few Grep/Glob/Read calls) to orient yourself is fine, but the deep dive — Explore subagents, `/research-first` — happens in Phase 1 after the scaffold exists. A user saying "add invite revocation" gives you the feature name (`revoke-invite`) immediately; you don't need to map the entire invite system first.
- **Implementing before understanding.** Jumping into code before building a mental model of the feature, the codebase area, or the spec's intent.
- Using a different package manager than what the repo specifies
- Force-pushing or destructive git operations without user confirmation
- Leaving the worktree without cleaning up (document how to clean up in PR description)
- **Bypassing /ship for "small" work.** Scope calibration (Phase 0, Step 4) adjusts depth for every task size — bug fixes get a light SPEC.md and calibrated testing. The workflow always runs; rigor scales. Implementing directly outside /ship means no spec (requirements lost on compaction), no state persistence, no QA, no PR, no review loop. A 4-file security fix still needs a spec that captures what "fixed" looks like, tests that verify it, and a PR that documents it.
- **Skipping `/swarm-implement` for "simple" changes.** `/swarm-implement` always runs — it owns scoped planning, implementation, and validation. Even small changes benefit from its verification cycle. Direct implementation outside it loses the independent validation and quality gate loop.
- **Hand-writing state files.** Never manually write `tmp/ship/state.json` or `tmp/ship/loop.md` as raw JSON/YAML. Always use `ship-init-state.sh`. Hand-written files are the most common cause of failed recovery — malformed JSON, missing fields, wrong YAML frontmatter — and the resulting bug (Phase 0 recovery cannot read the state) is invisible until context compaction, when it's too late.
- **Outputting a false completion promise.** Never output `<complete>SHIP COMPLETE</complete>` until ALL phases have genuinely completed and all Phase 6 verification checks pass. No hook in this repository reads the promise or keeps the run going; it is your claim to the user that the work is done, so a premature one ends the run with unfinished phases.
- **Rushing or skipping phases due to context concerns.** Never compress, abbreviate, or skip Phases 3-6 because you feel context is running low. Keep the state files current and a resumed session re-enters the correct phase with full context. A clean resume that re-enters at the right phase produces better outcomes than a compressed pass through multiple phases on fumes. Every phase loads its skill, runs its checklist, and completes fully — context pressure is never a valid reason to skip or abbreviate. If you catch yourself thinking "context is running low, let me quickly cover the remaining phases" — stop. That thought is the anti-pattern.

---

## Appendix: Reference and script index

| Path | Use when | Impact if skipped |
|---|---|---|
| `/swarm-implement` skill | Scoped planning, implementation, and validation (Phase 2) | Unvalidated implementation, missed acceptance criteria |
| `/writing-tests` + `/running-tests` skills | Test authoring and execution (Phase 3) | Regressions missed, untested acceptance criteria, undocumented gaps |
| `/commit-pr` skill | Writing the full PR body (after Phase 3) and updating it after subsequent phases | Inconsistent PR body, missing sections, stale description |
| `/reviewing-doc-drift` skill | Verifying documentation against the shipped code (Phase 4) | Docs drift from behavior, missed documentation surfaces |
| `/swarm-pr-feedback` + `/ci-fix-monitor` skills | Running the push → review → fix → CI/CD loop (Phase 5) | Missed feedback, unresolved threads, mechanical response to reviews, CI/CD failures not investigated |
| `references/worktree-setup.md` | Creating worktree (Phase 0, Step 1) | Work bleeds into main directory |
| `references/capability-detection.md` | Detecting execution context (Phase 0, Step 2) | Child skills receive wrong flags, phases skipped or run with wrong assumptions |
| `references/state-initialization.md` | Activating execution state (Phase 1, Step 3) | Phase 0 recovery cannot resume the workflow |
| `references/pr-creation.md` | Creating draft PR after implementation (between Phase 2 and Phase 3) | Test results lost on compaction (no PR to post to) |
| `references/completion-checklist.md` | Final verification (Phase 6) | Incomplete work ships as "done" |

