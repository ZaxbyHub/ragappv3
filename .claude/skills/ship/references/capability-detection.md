Use when: Phase 0, Step 2 — detecting execution context and available capabilities
Priority: P0
Impact: Without capability detection, child skills receive wrong flags and phases are skipped or run with wrong assumptions

---

# Capability Detection

Detect what capabilities are available before starting work. For each capability, resolve using:

1. **User-specified override** → respect unconditionally
2. **Default assumption + runtime probe** → test the environment
3. **Degradation path** → if the probe fails

## Probe table

| Capability | Probe | If unavailable |
|---|---|---|
| GitHub CLI | `gh auth status` | Skip draft PR creation (after Phase 2) and review (Phase 5) |
| Quality gate commands | Read `package.json` `scripts` field; check for `pnpm`/`npm`/`yarn`; accept user `--test-cmd` / `--typecheck-cmd` / `--lint-cmd` overrides | Use discovered commands; halt if no typecheck AND no test command works |
| Browser automation | Check whether browser tools (e.g. Playwright via `frontend/e2e/`, or a browser MCP server) are available in this session | Substitute Bash-based testing; tell `/swarm-implement` that browser checks are unavailable so acceptance checks are adapted. When available, use it for UI acceptance checks and screenshots in Phase 3. |
| macOS computer use | Check if `mcp__peekaboo__*` tools are available | Skip OS-level testing; document gap |
| Docker execution (`--implement-docker`) | User passes `--implement-docker` (optionally with compose file path) | Host execution (default). When passed, run Phase 2 quality gates inside that compose environment (using the compose file path if one was given). |
| Explore subagent | Check whether subagent delegation is available | Use direct codebase exploration (Glob, Grep, Read) |

## Recording results

Record what's available. These results are stored in `tmp/ship/state.json` (created in Phase 1) under the `capabilities` and `qualityGates` fields, and flow through all subsequent phases as flags to child skills.

## Communicating to user

If any capability is unavailable: briefly state which capabilities are missing and what will be skipped or degraded. Keep to 2-3 sentences. Frame as a **negotiation checkpoint** — the user may be able to fix the issue (e.g., re-authenticate `gh`, start Chrome extension) before work proceeds.

If all capabilities are available: proceed directly without discussion.

## Delegation stance

When ship is invoked with `--delegated` flag, or when operating in an isolated environment (worktree, container):

- Capability detection runs identically — same probes, same results recording.
- **Communication changes:** Results are recorded to `state.json` and flowed to child skills as explicit flags. Missing capabilities are documented but do NOT pause for user negotiation — degradation paths are pre-planned in each child skill.
- **Delegated autonomy:** Tell child skills (`/swarm-implement`, `/running-tests`) that they are running delegated, so they iterate within their approved action classes without per-action human approval.
