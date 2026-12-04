#!/usr/bin/env python3
"""SAST baseline integrity contract check.

Runs in CI (the Quality contracts job) alongside ``check_config_contract.py`` and
``check_pr_scope_drift.py``. It guards three integrity properties of the bandit
SAST gate that the gate itself cannot enforce:

1. **Workflow integrity (C-005):** ``.github/workflows/ci.yml`` must define a
   ``sast`` job whose step command runs ``scripts/run_bandit.py``. Without this,
   a PR could replace the scan command (e.g. ``echo pass``) and the gate would
   silently stop protecting anything.

2. **Scope integrity (C-003):** ``scripts/run_bandit.py``'s ``TARGET`` constant
   must equal the expected ``backend/app``. The scan scope is otherwise a single
   script-level constant a PR could silently shrink or redirect.

3. **Baseline-expansion gate (C-002):** when ``backend/security/bandit-baseline.json``
   is modified on a PR, the number of suppressed findings must NOT increase unless
   ``SAST_ALLOW_BASELINE_EXPANSION=1`` is set. Baseline growth suppresses findings —
   i.e. it weakens the gate — so it must be a deliberate, CI-visible act. When
   expansion is allowed, the newly-suppressed finding IDs are printed so a reviewer
   sees exactly what is being silenced. The initial creation of the baseline (no
   prior version on the merge-base) is permitted as seeding.

Exit non-zero on any violation. Run from the repository root.
"""

from __future__ import annotations

import importlib.util as _ilu
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CI_FILE = ROOT / ".github" / "workflows" / "ci.yml"
RUN_BANDIT = ROOT / "scripts" / "run_bandit.py"
BASELINE = ROOT / "backend" / "security" / "bandit-baseline.json"

# Shared hardened git plumbing (issue #740): NUL-delimited listings,
# bounded timeouts, OSError tolerance. Loaded file-relative so the module
# resolves identically under `python scripts/check_sast_baseline.py` and
# under test loaders that spec-load this script without scripts/ on sys.path.
_gate_git_spec = _ilu.spec_from_file_location(
    "_gate_git", Path(__file__).resolve().parent / "_gate_git.py"
)
_gate_git = _ilu.module_from_spec(_gate_git_spec)
_gate_git_spec.loader.exec_module(_gate_git)

EXPECTED_TARGETS = (
    "backend/app",
    # Operator-facing backup/restore and migration scripts are included in
    # the scan because they handle backup data and database migrations.
    "scripts/backup_set.py",
    "scripts/restore.py",
    "scripts/backup_sqlite.py",
    "scripts/migrate_memories.py",
    "scripts/_backup_cipher.py",
)
ALLOW_EXPANSION = os.environ.get("SAST_ALLOW_BASELINE_EXPANSION") == "1"


def fail(message: str) -> None:
    print(f"sast-baseline: {message}", file=sys.stderr)


def _git_fault(message: str) -> bool:
    """Handle a git-cannot-answer fault (binary missing / timeout / OSError —
    NOT a command that ran and exited non-zero). Under GITHUB_ACTIONS the
    gate fails closed (a monitoring gate must not print "all checks passed"
    on an instrument fault — PR #1045 review, PRR-008/F2-01); locally it
    degrades with a note. Returns True when the caller should fail."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        fail(message)
        return True
    print(f"sast-baseline: note — {message}; continuing with local degrade", file=sys.stderr)
    return False


def run_git(args: list[str]) -> str:
    """Bounded, OSError-tolerant git text call (content verbs).

    Returns "" when git cannot answer (missing binary, hang past
    GIT_TIMEOUT_SECONDS, non-zero exit) — the callers treat that as "no
    answer", never as an empty list that would silently satisfy a check.
    """
    proc = _gate_git.run_git(ROOT, *args)
    if proc is None or proc.returncode != 0:
        return ""
    return proc.stdout or ""


def changed_files() -> list[str] | None:
    """Changed files on this PR vs the merge-base with master (best-effort).

    Returns None when git could not answer at all (binary missing, timed
    out, OSError) — the caller decides skip-with-note locally vs fail-closed
    in CI. A returned [] is a real, empty answer (no changed files).

    Listings go through the shared NUL-delimited helper, so a non-ASCII or
    whitespace-edged tracked path arrives raw instead of core.quotePath
    C-quoted and can never silently evade a glob or prefix match.
    """
    for base in (
        os.environ.get("PR_SCOPE_DRIFT_BASE"),
        f"origin/{os.environ['GITHUB_BASE_REF']}" if os.environ.get("GITHUB_BASE_REF") else None,
        "origin/master",
    ):
        if not base:
            continue
        mb_lines = _gate_git.git_lines(ROOT, "merge-base", base, "HEAD")
        if mb_lines is None:
            return None
        if not mb_lines:
            continue
        diff = _gate_git.git_lines(ROOT, "diff", "--name-only", f"{mb_lines[0]}..HEAD")
        if diff is None:
            return None
        if diff:
            return diff
        return []
    # Local fallback.
    diff = _gate_git.git_lines(ROOT, "diff", "--name-only", "HEAD~1..HEAD")
    if diff is None:
        return None
    return diff


def _sast_job_block(text: str) -> str | None:
    """The `sast:` job's own text block (indentation-delimited), or None.

    Stdlib indentation walk scoped to the `jobs:` mapping (PR #1045 review,
    PRR-005/ST-05: the previous first-match-anywhere walk let a decoy
    2-space `sast:` key planted above `jobs:` hijack the extraction). The
    block starts at the `  sast:` key INSIDE the top-level `jobs:` mapping
    and ends at the next key at the same indentation.
    """
    lines = text.splitlines()
    jobs_start = None
    for idx, line in enumerate(lines):
        if re.match(r"^jobs:\s*(#.*)?$", line):
            jobs_start = idx
            break
    if jobs_start is None:
        return None
    start = None
    for idx in range(jobs_start + 1, len(lines)):
        line = lines[idx]
        if line.strip() and not line.startswith(" "):
            break  # next top-level key — jobs: mapping ended, no sast job
        if re.match(r"^  sast:\s*(#.*)?$", line):
            start = idx
            break
    if start is None:
        return None
    block: list[str] = [lines[start]]
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith("  "):
            break
        if re.match(r"^  \S", line) and not line.startswith("   "):
            break  # next job key at the same two-space indent
        block.append(line)
    return "\n".join(block)


def _invokes_run_bandit(cmd: str) -> bool:
    """True when a `run:` command is a real python invocation of the gated
    scan (PRR-005/ST-04: the substring test let `run: echo run_bandit.py`
    satisfy C-005). The FIRST shell token must be the python interpreter and
    the command must carry the script path without --update-baseline.
    """
    cmd = cmd.strip()
    if "--update-baseline" in cmd:
        return False
    first = re.split(r"[\s|;&]+", cmd, maxsplit=1)[0] if cmd else ""
    if first not in ("python", "python3"):
        return False
    return bool(re.search(r"(?:^|[\s\"'/\\])run_bandit\.py(?:[\s\"']|$)", cmd))


def check_workflow_integrity() -> bool:
    """C-005: the ci.yml `sast` job itself must run run_bandit.py (gated mode)."""
    if not CI_FILE.exists():
        fail(f"{CI_FILE.relative_to(ROOT)} not found")
        return False
    text = CI_FILE.read_text(encoding="utf-8")
    block = _sast_job_block(text)
    if block is None:
        fail("C-005: .github/workflows/ci.yml has no `sast:` job — SAST gate is missing")
        return False
    # Require a `run:` step INSIDE the sast job whose command actually invokes
    # the gated scan: a python-first command carrying run_bandit.py with NO
    # --update-baseline (PRR-005). A PR could otherwise swap the gated scan
    # for an echo/printf mentioning the script or move it out of the job and
    # the gate would never fail.
    runs_run_bandit = False
    for m in re.finditer(r"^\s*run:\s*([^#\n]*)", block, re.MULTILINE):
        if _invokes_run_bandit(m.group(1)):
            runs_run_bandit = True
            break
    if not runs_run_bandit:
        fail(
            "C-005: the `sast:` job in .github/workflows/ci.yml has no `run:` "
            "step invoking run_bandit.py (gated mode) — the gate command may "
            "have been replaced or moved out of the sast job"
        )
        return False
    return True


def check_scope_integrity() -> bool:
    """C-003: run_bandit.py's TARGETS tuple must be exactly the expected set."""
    if not RUN_BANDIT.exists():
        fail(f"{RUN_BANDIT.relative_to(ROOT)} not found")
        return False
    text = RUN_BANDIT.read_text(encoding="utf-8")
    # Match the module-level TARGETS tuple assignment. Anchored to avoid
    # matching comments or substrings; each element is a quoted literal.
    m = re.search(r'^TARGETS\s*=\s*\(([^)]*)\)', text, re.MULTILINE)
    if not m:
        fail(
            "C-003: could not find a module-level `TARGETS = (...)` assignment in "
            "scripts/run_bandit.py — scan scope is not verifiable"
        )
        return False
    targets = tuple(re.findall(r'["\']([^"\']+)["\']', m.group(1)))
    if targets != EXPECTED_TARGETS:
        fail(
            f"C-003: run_bandit.py TARGETS is {targets!r}, expected {EXPECTED_TARGETS!r}. "
            "Shrinking or redirecting the SAST scope requires updating the expected "
            "value in scripts/check_sast_baseline.py deliberately."
        )
        return False
    return True


def _baseline_count(path_or_text: str | None, *, is_path: bool) -> int | None:
    if path_or_text is None:
        return None
    try:
        data = json.loads(path_or_text) if not is_path else json.loads(
            Path(path_or_text).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    return len(data.get("results", []))


def _diff_added_keys(prev_text: str) -> list[str]:
    """Finding identities present in the current baseline but absent from ``prev_text``.

    Issue #935 item 3: identities are CONTENT-keyed on
    (test_id, filename, issue_text) with per-key occurrence counts — a
    multiset comparison. Keying on line numbers made every pure line
    drift (an unrelated edit shifting scanned files) print under
    "Newly-suppressed IDs" with a zero count delta, training reviewers to
    ignore the swap list. A duplicate occurrence of an existing identity
    still counts as an add, so trading two findings for one cannot hide.
    """
    try:
        prev_data = json.loads(prev_text)
        cur_data = json.loads(BASELINE.read_text(encoding="utf-8"))

        def _key(r: dict) -> str:
            fn = r.get("filename", "").replace("\\", "/")
            return f"{r.get('test_id', '?')} {fn} :: {r.get('issue_text', '?')}"

        prev_counts: Counter[str] = Counter(
            _key(r) for r in prev_data.get("results", [])
        )
        cur_counts: Counter[str] = Counter(
            _key(r) for r in cur_data.get("results", [])
        )
        added: list[str] = []
        for identity, n in cur_counts.items():
            for _ in range(n - prev_counts.get(identity, 0)):
                added.append(identity)
        return sorted(added)
    except (OSError, ValueError):
        return []


def check_baseline_expansion(paths: list[str]) -> bool:
    """C-002: baseline finding count must not grow on a PR without an explicit allow."""
    baseline_rel = "backend/security/bandit-baseline.json"

    # Fail-closed: if the baseline is locally modified but changed_files() could
    # not determine the PR diff (e.g. base resolution failed), we cannot verify
    # expansion — refuse to pass silently.
    status = _gate_git.run_git(ROOT, "status", "--porcelain", "--", baseline_rel)
    baseline_locally_modified = bool(
        status is not None and status.returncode == 0 and (status.stdout or "").strip()
    )
    if baseline_rel not in paths:
        if baseline_locally_modified:
            fail(
                f"C-002: {baseline_rel} is modified but the PR diff could not be "
                "determined (base ref unresolved); cannot verify baseline did not expand"
            )
            return False
        return True  # baseline untouched — nothing to gate

    if not BASELINE.exists():
        fail(f"{baseline_rel} is in the diff but absent from the working tree")
        return False

    # Find the prior version of the baseline on the merge-base / master. If there
    # is none, this is the initial seeding commit — allowed.
    prev_text = None
    for base in (
        os.environ.get("PR_SCOPE_DRIFT_BASE"),
        f"origin/{os.environ['GITHUB_BASE_REF']}" if os.environ.get("GITHUB_BASE_REF") else None,
        "origin/master",
    ):
        if not base:
            continue
        mb_lines = _gate_git.git_lines(ROOT, "merge-base", base, "HEAD")
        if mb_lines is None:
            # git itself could not answer (broken/timeout) — distinct from a
            # legitimate non-answer; never treat as "initial seeding"
            # (PR #1045 review, ST-06).
            if _git_fault(f"git merge-base against {base} could not run; cannot verify baseline did not expand"):
                return False
            return True
        if not mb_lines:
            continue
        show = _gate_git.run_git(ROOT, "show", f"{mb_lines[0]}:{baseline_rel}")
        if show is None:
            if _git_fault(f"git show {mb_lines[0]}:{baseline_rel} could not run; cannot verify baseline did not expand"):
                return False
            return True
        if show.returncode == 0:
            prev_text = show.stdout
            break

    current_count = _baseline_count(str(BASELINE), is_path=True)
    if current_count is None:
        fail(f"{baseline_rel} is not valid JSON — regenerate with run_bandit.py --update-baseline")
        return False

    if prev_text is None:
        # No prior baseline on the base branch → initial seeding. Allowed.
        print(
            f"sast-baseline: initial baseline seeded ({current_count} findings) "
            f"— C-002 expansion gate does not apply to creation"
        )
        return True

    prev_count = _baseline_count(prev_text, is_path=False)
    if prev_count is None:
        # Prior baseline existed but was corrupt — can't compare; fail safe.
        fail(
            f"prior {baseline_rel} on the base branch is not valid JSON; "
            "cannot verify baseline did not expand"
        )
        return False

    delta = current_count - prev_count
    added = _diff_added_keys(prev_text)

    if delta <= 0:
        # Did not grow. Advisory only — returns True below. Content-keyed
        # identities (issue #935 item 3): pure line drift prints nothing,
        # and a same-identity occurrence move (fix one finding in a file,
        # add another of the same rule/message in that file) is invisible
        # here by design; run_bandit.py --update-baseline remains the
        # line-keyed surface for file:line swap review (PR #1113 OOB F-05;
        # a code-snippet key would catch relocations — future option).
        if added:
            print(
                f"sast-baseline: baseline {baseline_rel} did not grow "
                f"({prev_count} -> {current_count}) but finding identities "
                "changed (content-keyed: line shifts are not swaps). "
                "Newly-suppressed IDs (review the swap):"
            )
            for key in added:
                print(f"  + {key}")
        else:
            print(
                f"sast-baseline: baseline {baseline_rel} changed but did not grow "
                f"({prev_count} -> {current_count}); OK"
            )
        return True

    # Baseline grew — suppresses new findings.
    if ALLOW_EXPANSION:
        print(
            f"sast-baseline: SAST_ALLOW_BASELINE_EXPANSION=1 — baseline grew by "
            f"{delta} ({prev_count} -> {current_count}). Newly-suppressed findings "
            "MUST be justified in the PR:"
        )
        for key in added:
            print(f"  + {key}")
        return True

    fail(
        f"C-002: {baseline_rel} grew by {delta} finding(s) ({prev_count} -> "
        f"{current_count}). Baseline expansion suppresses findings and weakens the "
        "gate. Either FIX the new findings, or — if they are acceptable pre-existing "
        "debt — re-run with SAST_ALLOW_BASELINE_EXPANSION=1 and justify each "
        "newly-suppressed ID in the PR description. Newly-suppressed findings:"
    )
    for key in added:
        print(f"  + {key}", file=sys.stderr)
    return False


def main() -> int:
    paths = changed_files()
    if paths is None:
        # git could not answer at all: fail closed in CI, degrade with a
        # note locally (PR #1045 review, PRR-008 — this gate used to print
        # "all checks passed" on exactly this fault).
        if _git_fault("git could not determine the changed-file set; the C-002 baseline-expansion gate cannot run"):
            return 1
        return 0
    ok = True
    if not check_workflow_integrity():
        ok = False
    if not check_scope_integrity():
        ok = False
    if not check_baseline_expansion(paths):
        ok = False
    if ok:
        print("sast-baseline: all checks passed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
