"""Issue #760 — agent workflow skills stop citing nonexistent steps, unsafe git
practices and stale artifact templates.

Each test pins one acceptance criterion (AC1-AC11; AC12 is pinned by
``test_skill_tree_collapse.py::test_runner_specific_skills_stay_in_their_tree``).
The checks only read files and run read-only git commands (``ls-files``,
``check-ignore``); nothing is published.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILL_TREES = (".claude/skills", ".agents/skills", ".opencode/skills")


def _read(relative_path: str) -> str:
    return (REPO / relative_path).read_text(encoding="utf-8")


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=False
    )


def _tracked(relative_path: str) -> bool:
    return _git("ls-files", "--error-unmatch", relative_path).returncode == 0


def _section(text: str, heading: str) -> str:
    """Body of the ``## heading`` section, up to the next ``## `` heading that
    sits outside a fenced code block (templates inside fences carry ``## ``)."""
    lines = text.splitlines(keepends=True)
    assert heading + "\n" in lines, f"section {heading!r} not found"
    body: list[str] = []
    in_fence = False
    for line in lines[lines.index(heading + "\n") + 1 :]:
        if line.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and line.startswith("## "):
            break
        body.append(line)
    return "".join(body)


def _fenced_blocks(text: str) -> list[str]:
    return re.findall(r"^```[a-z]*\n(.*?)^```", text, re.M | re.S)


def _h2(block: str) -> list[str]:
    return re.findall(r"^## .+$", block, re.M)


def _skill_or_command_exists(name: str) -> bool:
    if any((REPO / tree / name).is_dir() for tree in SKILL_TREES):
        return True
    return (REPO / ".claude" / "commands" / f"{name}.md").is_file()


def test_ac1_issue_tracer_pr_template_carries_commit_pr_body_sections() -> None:
    commit_pr = _read(".agents/skills/commit-pr/SKILL.md")
    (template_block,) = _fenced_blocks(_section(commit_pr, "## PR Body Template"))
    # `## Review follow-up` is conditional on review feedback, so a template for
    # a fresh issue-closing PR need not carry it; every other heading is required.
    required = [h for h in _h2(template_block) if h != "## Review follow-up"]
    assert len(required) >= 3, f"commit-pr PR body template parse drifted: {required}"
    template = _read(".agents/skills/issue-tracer/assets/pr-template.md")
    missing = sorted(
        h for h in required if not re.search(rf"^{re.escape(h)}$", template, re.M)
    )
    assert missing == []


def test_ac2_gh_issues_never_clears_credential_helper_or_embeds_token_in_url() -> None:
    skill = _read(".claude/skills/gh-issues/SKILL.md")
    unsafe = re.compile(r'credential\.helper ""|https://[^ ]*\$GH_TOKEN@')
    hits = [
        f"{lineno}: {line.strip()}"
        for lineno, line in enumerate(skill.splitlines(), start=1)
        if unsafe.search(line)
    ]
    assert hits == []


def _unresolved_slash_names(text: str) -> set[str]:
    names = set(re.findall(r"`/([a-z][a-z-]+)`", text)) - {"ship"}
    return {f"/{n}" for n in names if not _skill_or_command_exists(n)}


def test_ac3_ship_references_only_existing_skills_or_commands() -> None:
    ship_docs = sorted((REPO / ".claude/skills/ship").rglob("*.md"))
    assert REPO / ".claude/skills/ship/SKILL.md" in ship_docs
    unresolved = sorted(
        f"{path.relative_to(REPO).as_posix()}: {name}"
        for path in ship_docs
        for name in _unresolved_slash_names(path.read_text(encoding="utf-8"))
    )
    assert unresolved == []


def test_ac4_swarm_skill_does_not_contradict_tracked_swarm_mode() -> None:
    swarm_skill = _read(".agents/skills/swarm/SKILL.md")
    contradictions = int(
        _tracked(".claude/session/swarm-mode.md")
        and "permanently change" in swarm_skill
    )
    assert contradictions == 0, (
        ".claude/session/swarm-mode.md is tracked, yet swarm/SKILL.md claims enabling "
        "swarm mode does not permanently change project behavior"
    )


def test_ac5_swarm_mode_contract_is_tracked_and_enabled() -> None:
    assert _tracked(".claude/session/swarm-mode.md")
    contract = _read(".claude/session/swarm-mode.md")
    assert re.search(r"^Swarm mode is enabled\b", contract, re.M), contract[:200]


def test_ac6_swarm_pr_subscribe_cites_real_commit_pr_steps_and_links() -> None:
    skill_dir = REPO / ".opencode/skills/swarm-pr-subscribe"
    skill = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    workflow = _section(_read(".agents/skills/commit-pr/SKILL.md"), "## Workflow")
    steps = set(re.findall(r"^(\d+[a-z]?)\. ", workflow, re.M))
    assert steps, "commit-pr workflow step parse drifted"
    cited_steps = re.findall(r"commit-pr skill's\s+Step\s+(\d+[a-z]?)", skill)
    links = re.findall(r"(\.\./[^\s)`]+/SKILL\.md)", skill)
    unresolved = [f"Step {s}" for s in cited_steps if s not in steps]
    unresolved += [link for link in links if not (skill_dir / link).resolve().is_file()]
    assert sorted(unresolved) == []


def test_ac7_autonomous_loops_references_exist() -> None:
    skill = _read(".claude/skills/autonomous-loops/SKILL.md")
    missing: set[str] = set()
    for path in re.findall(r"\bscripts/[\w./-]+\.(?:js|ts|py|sh)\b", skill):
        if not (REPO / path).is_file():
            missing.add(path)
    for path in re.findall(r"(?<![\w./~])skills/[\w-]+/", skill):
        if not (REPO / ".claude" / path).is_dir():
            missing.add(path)
    for name in re.findall(r"`/([a-z][a-z-]+)`", skill):
        if not _skill_or_command_exists(name):
            missing.add(f"/{name}")
    if "continuous-agent-loop" in skill and not _skill_or_command_exists(
        "continuous-agent-loop"
    ):
        missing.add("continuous-agent-loop")
    assert sorted(missing) == []


def test_ac8_claude_issue_trace_root_is_gitignored() -> None:
    agent = _read(".claude/agents/issue-tracer.md")
    match = re.search(r"`([\w./-]+)/<[^>]+>/`", agent)
    assert match, "trace root not found in .claude/agents/issue-tracer.md"
    root = match.group(1)
    result = _git("check-ignore", "--no-index", "-q", f"{root}/probe/01-intake.md")
    assert result.returncode == 0, (
        f"{root}/ is not gitignored ({result.stderr.strip()})"
    )


def test_ac9_critic_review_templates_share_one_heading_set() -> None:
    refs = ".agents/skills/issue-tracer/references"
    critic_gate = _section(_read(f"{refs}/critic-gate.md"), "## Fallback Invocation")
    (fallback,) = _fenced_blocks(critic_gate)
    artifacts = _section(
        _read(f"{refs}/evidence-artifacts.md"), "## `06-critic-review.md`"
    )
    (artifact,) = _fenced_blocks(artifacts)
    a, b = _h2(fallback), _h2(artifact)
    assert a and b, "critic template parse drifted"
    assert sorted(set(a) ^ set(b)) == []


def test_ac10_swarm_pr_review_does_not_require_opencode_plugin_artifacts() -> None:
    skill = _read(".agents/skills/swarm-pr-review/SKILL.md")
    hits = [
        f"{lineno}: {line.strip()}"
        for lineno, line in enumerate(skill.splitlines(), start=1)
        if re.search(r"bun:test|\.swarm/repo-graph\.json", line)
    ]
    assert hits == []


def test_ac11_no_stale_session_notes_tracked() -> None:
    listed = _git("ls-files", ".claude/session")
    assert listed.returncode == 0, listed.stderr
    stale = [
        path
        for path in listed.stdout.splitlines()
        if path != ".claude/session/swarm-mode.md"
    ]
    assert stale == []


def test_swarm_and_unswarm_use_the_marker_paths_claude_md_checks() -> None:
    claude_md = _read("CLAUDE.md")
    match = re.search(r"If `([^`]+/swarm-mode\.md)` exists", claude_md)
    assert match, "swarm-mode marker path not found in CLAUDE.md"
    marker = match.group(1)
    off = re.search(r"`([^`]+/swarm-off)` does not", claude_md)
    assert off, "swarm-off override path not found in CLAUDE.md"
    off_marker = off.group(1)
    for pattern, expected in (
        (r"`([\w./-]*swarm-mode\.md)`", marker),
        (r"`([\w./-]*swarm-off)`", off_marker),
    ):
        paths = {
            skill: set(re.findall(pattern, _read(skill)))
            for skill in (".agents/skills/swarm/SKILL.md", ".agents/skills/unswarm/SKILL.md")
        }
        assert {skill: found - {expected} for skill, found in paths.items()} == {
            skill: set() for skill in paths
        }
        assert all(expected in found for found in paths.values()), paths
    # /unswarm's off-switch must never reach a commit; the enabling marker is tracked.
    ignored = _git("check-ignore", "--no-index", "-q", off_marker)
    assert ignored.returncode == 0, f"{off_marker} is not gitignored ({ignored.stderr.strip()})"
    assert _tracked(marker)
