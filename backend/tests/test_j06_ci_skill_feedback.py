"""Regression checks for the CI guidance tightened in PR #1337."""

import re
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[2] / ".agents" / "skills"
FIXED_JOB_COUNT = re.compile(
    r"\b(?:four|4)\s+(?:(?:real|required|ci)\s+)*(?:jobs|gates)\b",
    re.IGNORECASE,
)
TARGETED_BACKEND = re.compile(
    r"\bCI runs\s*(?:\*\*)?only a (?:narrow )?targeted subset\b",
    re.IGNORECASE,
)
NON_GATING_COVERAGE = re.compile(
    r"cannot fail the job|informational coverage|"
    r"coverage[^.\n]*\b(?:advisory[- ]only|non[- ]blocking)\b|"
    r"continue-on-error\s*:\s*true",
    re.IGNORECASE,
)


def _skill(name: str) -> str:
    return (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")


def test_ci_monitor_has_no_four_job_completion_shortcut():
    text = _skill("ci-fix-monitor")
    assert not FIXED_JOB_COUNT.search(text), (
        "CI guidance limits the rollup to four jobs"
    )


@pytest.mark.parametrize(
    ("name", "obsolete", "alternate_wording"),
    [
        (
            "running-tests",
            TARGETED_BACKEND,
            "CI runs only a narrow targeted subset of the backend tests.",
        ),
        (
            "ci-fix-monitor",
            NON_GATING_COVERAGE,
            "The coverage step is advisory-only, which never blocks the job.",
        ),
        (
            "tech-debt-ci-review",
            NON_GATING_COVERAGE,
            "The coverage step (continue-on-error: true) is non-blocking.",
        ),
    ],
)
def test_ci_skill_rejects_reworded_stale_claims(name, obsolete, alternate_wording):
    assert obsolete.search(alternate_wording), "the check must catch the review example"
    assert not obsolete.search(_skill(name)), f"{name} repeats obsolete CI guidance"
