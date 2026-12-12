"""Issue-tracer plan gate: the round-6 consult must be recorded before round 7.

The escalation ladder in `references/critic-gate.md` requires one consult once a
phase-3 plan loop reaches round 6, and on any STALLED round before the next one
runs. `scripts/trace-check.sh` enforces the rest of the ledger protocol but had
no rule for this, so a trace could run round 7, 8, ... with no consult and still
pass the phase-3 gate. Measured evidence for the defect: a real 7-round trace
dispatched the plan critic seven times with no consult dispatch in between.

These tests drive the real script against fixture traces. They are skipped where
no bash is available (a Windows checkout without Git Bash); CI runs them.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".agents" / "skills" / "issue-tracer" / "scripts" / "trace-check.sh"
TRACES_ROOT = REPO / ".agents" / "issue-traces"

BASH_CANDIDATES = (
    # Git Bash first: on Windows `shutil.which("bash")` resolves to the WSL
    # launcher in system32, which cannot see the /e/... paths used here.
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    "/bin/bash",
    "/usr/bin/bash",
)


def _bash() -> str:
    for candidate in BASH_CANDIDATES:
        if candidate and Path(candidate).exists():
            return candidate
    which = shutil.which("bash")
    if which and "system32" not in which.lower():
        return which
    pytest.skip("no POSIX bash available; the trace-check gate is a shell script")


pytestmark = pytest.mark.skipif(
    not SCRIPT.exists(), reason="issue-tracer skill scripts are not present"
)


def _shell_path(path: Path) -> str:
    """Translate a Windows path to the /c/... form Git Bash understands."""
    resolved = path.resolve()
    parts = resolved.parts
    if parts and parts[0].endswith(":\\"):
        drive = parts[0][0].lower()
        return "/" + drive + "/" + "/".join(parts[1:])
    return resolved.as_posix()


def _write_trace(root: Path, *, rounds: int, consult: bool) -> Path:
    trace = root / ("with-consult" if consult else "no-consult")
    trace.mkdir(parents=True)

    review = [
        "# Critic review\n\n",
        "## Reviewed SHA / diff hash\n\nsynthetic\n\n",
        "## Verdict\n\nAPPROVE\n\n",
        "## Check replay\n\nn/a\n\n",
    ]
    for n in range(1, rounds + 1):
        verdict = "APPROVE" if n == rounds else "NEEDS_REVISION"
        review.append(
            f"## Round {n}\n\n### Verdict\n\n{verdict}\n\n### Progress\n\n"
            f"progress: round {n} open=1\n\nOWNER: None\n\n"
        )
    (trace / "06-critic-review.md").write_text("".join(review), encoding="utf-8")

    (trace / "05-fix-plan.md").write_text(
        textwrap.dedent(
            """\
            # Fix plan

            ## Selected Fix

            x

            ## Candidate Fixes

            x

            ## Impact Analysis

            x

            ## Anticipated Defect-Class Sweep (Phase 4.2)

            x
            """
        ),
        encoding="utf-8",
    )

    ledger = [
        "# Findings ledger\n\n",
        "| ID | round opened | class | verbatim claim | response | status |\n",
        "|---|---|---|---|---|---|\n",
        "| PC-1 | 1 | BLOCKING | claim | fixed | CLOSED |\n\n",
        "## Progress\n\n",
    ]
    for n in range(2, rounds + 1):
        ledger.append(f"progress: round {n} open=1\n")
    if consult:
        ledger.append("\n## Consult (round 6)\n\nstall class: NONE. recommendation: revise.\n")
    (trace / "06a-findings-ledger.md").write_text("".join(ledger), encoding="utf-8")

    (trace / "07-approved-plan.md").write_text("# Approved plan\n\n- [ ] approved\n", encoding="utf-8")
    return trace


def _state_for(trace: Path, bash: str) -> None:
    """Write a v3 state.md whose plan-critic row is bound to HEAD and the tree id."""
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.strip()
    tree = subprocess.run(
        [bash, _shell_path(SCRIPT), "tree-id"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (trace / "state.md").write_text(
        "protocol: 3.0.0\n"
        f"phase0-tree-id: {tree}\n\n"
        "| gate | verdict | commit | tree | file |\n"
        "|---|---|---|---|---|\n"
        f"| plan-critic | APPROVE | {head} | {tree} | 06-critic-review.md |\n",
        encoding="utf-8",
    )


def _run_phase3(trace: Path, bash: str) -> str:
    result = subprocess.run(
        [
            bash,
            _shell_path(SCRIPT),
            "phase",
            "3",
            "--slug",
            "consult-gate-test",
            "--trace-dir",
            _shell_path(trace),
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result.stdout + result.stderr


@pytest.fixture()
def trace_root():
    """A unique fixture root the script accepts, always removed afterwards."""
    root = TRACES_ROOT / f".consult-gate-test-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=False)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_round_seven_without_a_consult_fails(trace_root):
    bash = _bash()
    trace = _write_trace(trace_root, rounds=7, consult=False)
    _state_for(trace, bash)

    output = _run_phase3(trace, bash)

    assert "plan-consult-recorded" in output, output
    assert "FAIL plan-consult-recorded" in output, (
        "a 7-round trace with no recorded consult must fail the phase-3 gate:\n"
        + output
    )


def test_round_seven_with_a_consult_passes(trace_root):
    bash = _bash()
    trace = _write_trace(trace_root, rounds=7, consult=True)
    _state_for(trace, bash)

    output = _run_phase3(trace, bash)

    assert "OK plan-consult-recorded" in output, (
        "a recorded '## Consult (round N)' section must satisfy the rule:\n" + output
    )


def test_round_six_alone_is_not_yet_a_failure(trace_root):
    """At round 6 the consult is the pending next action, not a missed one."""
    bash = _bash()
    trace = _write_trace(trace_root, rounds=6, consult=False)
    _state_for(trace, bash)

    output = _run_phase3(trace, bash)

    assert "FAIL plan-consult-recorded" not in output, (
        "round 6 must not fail before the consult has had a chance to run:\n" + output
    )
