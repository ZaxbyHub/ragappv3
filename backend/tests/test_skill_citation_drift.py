"""Regression checks for issue #761/#762 skill references and runner guidance."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _read(relative_path: str) -> str:
    return (REPO / relative_path).read_text(encoding="utf-8")

def test_generated_async_generator_example_names_real_test_classes() -> None:
    skill = _read(
        ".opencode/skills/generated/e2e-regression-async-generators/SKILL.md"
    )
    example = skill.split("## Example\n", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    references = re.findall(r"`(backend/tests/[^`]+\.py)::([A-Za-z_]\w*)`", example)
    assert references, "expected a repository test example"
    for relative_path, name in references:
        path = REPO / relative_path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        defined = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert name in defined, f"skill cites a missing test: {relative_path}::{name}"


def test_loop_quick_reference_does_not_invert_auto_phase_gate_behavior() -> None:
    skill = _read(".opencode/skills/loop/SKILL.md")
    rows = [
        line
        for line in skill.splitlines()
        if line.startswith("|") and "Pause at phase gates" in line
    ]
    assert len(rows) == 1, "expected one Pause at phase gates table row"
    columns = [part.strip() for part in rows[0].strip("|").split("|")]
    assert len(columns) >= 3, f"malformed autonomy table row: {rows[0]}"
    auto_value = columns[1].split()[0].casefold()
    assert auto_value == "no", (
        "auto proceeds across phase gates without prompting, so the auto column "
        f"must say No: {rows[0]}"
    )


def test_post_removal_skill_has_one_consistent_remaining_reference_rule() -> None:
    skill = _read(".opencode/skills/generated/post-removal-sweep/SKILL.md")
    forbidden = skill.split("## Forbidden Shortcuts", maxsplit=1)[-1].split(
        "## ", maxsplit=1
    )[0]
    reviewer_checks = skill.split("## Reviewer Checks", maxsplit=1)[-1]
    forbids_remaining = bool(
        re.search(r"(?i)(?:do not|never).{0,80}remaining reference", forbidden)
    )
    permits_issue_exception = bool(
        re.search(
            r"(?i)remaining reference must be accompanied",
            reviewer_checks,
        )
    )
    assert not (forbids_remaining and permits_issue_exception), (
        "the skill forbids remaining references and also allows an issue-comment "
        "exception"
    )


def test_hidden_coupling_skill_names_only_tracked_frontend_test_files() -> None:
    skill = _read(".opencode/skills/generated/hidden-coupling-cochange/SKILL.md")
    cited = set(
        re.findall(r"\b[A-Za-z0-9_.-]+\.test.tsx?\b", skill)
    )
    files = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "frontend/src"],
        cwd=REPO,
        text=True,
        timeout=10,
    )
    tracked = {Path(path).name for path in files.split("\0") if path}
    missing = sorted(cited - tracked)
    assert not missing, f"skill cites frontend test files absent from the repo: {missing}"


def test_review_adapter_provenance_points_to_real_evidence_or_drops_claim() -> None:
    adapter = _read(".claude/skills/codebase-review-swarm/SKILL.md")
    claim = re.search(r"(?i)\bv7\b.{0,40}\bprovenance\b", adapter)
    if claim is None:
        return

    quote = chr(96)
    references = re.findall(quote + r"((?:docs|\.opencode)/[^' " + quote + r"]+)" + quote, adapter)
    evidence_paths = [
        REPO / path
        for path in references
        if (REPO / path).is_file()
        and re.search(
            r"(?i)\bv7\b|\bprovenance\b",
            (REPO / path).read_text(encoding="utf-8"),
        )
    ]
    assert evidence_paths, (
        "the adapter claims v7 source provenance but none of its referenced "
        "tracked documents supports that claim"
    )


def test_claude_runner_skills_do_not_prescribe_foreign_tools_or_main_branch() -> None:
    paths = [
        ".claude/skills/coding-agent/SKILL.md",
        ".claude/skills/plankton-code-quality/SKILL.md",
    ]
    violations: list[str] = []
    for relative_path in paths:
        content = _read(relative_path)
        for pattern, label in (
            (r"\bpty\s*:\s*true\b", "OpenClaw pty:true syntax"),
            (r"--yolo\b", "--yolo"),
            (r"\bpnpm\b", "pnpm"),
            (r"\borigin/main\b", "origin/main"),
            (r"\bgit\s+checkout\s+main\b", "checkout main"),
            (r"\bgit\s+worktree\s+add[^\n]*\bmain\b", "worktree add from main"),
        ):
            if re.search(pattern, content, re.IGNORECASE):
                violations.append(f"{relative_path}: {label}")
        for line in content.splitlines():
            if re.search(r"\bgh\s+pr\s+create\b", line) and "--draft" not in line:
                violations.append(f"{relative_path}: gh pr create without --draft")

    assert not violations, (
        "runner-specific skills prescribe host-foreign tools or branch/publish "
        f"instructions: {violations}"
    )


def test_deep_dive_default_update_uses_repository_default_branch() -> None:
    skill = _read(".claude/skills/deep-dive/SKILL.md")
    update_section = skill.split("update_main", maxsplit=1)[-1]
    hardcoded_main_commands = re.findall(
        r"(?im)^.*\bgit\s+(?:fetch\s+origin\s+main|checkout\s+main|"
        r"merge\s+--ff-only\s+origin/main)\b.*$",
        update_section,
    )
    assert not hardcoded_main_commands, (
        "the default update step assumes a branch named main: "
        f"{hardcoded_main_commands}"
    )
