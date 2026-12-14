"""Static CI wiring contract for the Windows grouped-backend stop smoke.

The hosted Windows job supplies the behavioral proof. These checks keep the
job reachable whenever its launch, stop, sender, or harness inputs change.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CI = REPO / ".github" / "workflows" / "ci.yml"
JOB = "windows-stop-smoke"
FILTER = "windows_stop"
HARNESS = "scripts/test_windows_stop_path.ps1"
ARMING_PATHS = (
    "start-services.ps1",
    "stop-services.ps1",
    "scripts/win_send_ctrl_break.py",
    "scripts/win_grouped_backend.py",
    HARNESS,
    "backend/tests/test_windows_stop_path_ci_contract.py",
    ".github/workflows/ci.yml",
)


def _workflow() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def test_windows_stop_smoke_is_armed_by_every_relevant_path():
    changes = _workflow()["jobs"]["changes"]
    assert changes["outputs"][FILTER] == "${{ steps.filter.outputs.windows_stop }}"
    filter_step = next(step for step in changes["steps"] if step.get("id") == "filter")
    filters = yaml.safe_load(filter_step["with"]["filters"])
    patterns = filters[FILTER]
    for path in ARMING_PATHS:
        assert any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns), (
            f"{path} must arm the Windows stop smoke: {patterns}"
        )


def test_windows_stop_smoke_job_runs_when_the_filter_matches():
    job = _workflow()["jobs"][JOB]
    assert job["runs-on"] == "windows-latest"
    assert job["needs"] == "changes" or job["needs"] == ["changes"]
    assert job["if"] in {
        "needs.changes.outputs.windows_stop == 'true'",
        "${{ needs.changes.outputs.windows_stop == 'true' }}",
    }
    assert isinstance(job.get("timeout-minutes"), int)
    assert 3 <= job["timeout-minutes"] <= 30
    assert job.get("continue-on-error", False) is False


def test_windows_stop_smoke_invokes_the_checked_in_harness():
    job = _workflow()["jobs"][JOB]
    assert (REPO / HARNESS).is_file()
    steps = job["steps"]
    assert any(
        str(step.get("uses", "")).startswith("actions/checkout@")
        and not step.get("if")
        and not step.get("continue-on-error", False)
        for step in steps
    )
    harness_steps = [
        step
        for step in steps
        if re.search(
            r"(?im)^\s*(?:&\s+)?(?:\./)?scripts[/\\]test_windows_stop_path\.ps1(?:\s|$)",
            step.get("run", ""),
        )
    ]
    assert len(harness_steps) == 1, "the checked-in PowerShell harness must run once"
    assert not harness_steps[0].get("if"), "the smoke step must not be conditional"
    assert harness_steps[0].get("continue-on-error", False) is False
