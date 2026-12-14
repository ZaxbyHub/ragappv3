"""Issue #760 — agent workflow skills stop citing nonexistent steps, unsafe git
practices and stale artifact templates.

Each test pins one acceptance criterion (AC1-AC11; AC12 is pinned by
``test_skill_tree_collapse.py::test_runner_specific_skills_stay_in_their_tree``).
The checks read files and run read-only git commands (``ls-files``,
``check-ignore``) against the repository. The remote-URL scrub test also runs
``git init`` / ``git remote add`` / ``git config`` and the skill's scrub block,
but only inside a throwaway temporary repository. Nothing is published.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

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


# Shared by the self-test below and the gh-issues doc scan, so the scan's
# pattern is the one the self-test pins.
TOKEN_IN_URL_RE = re.compile(r"https://[^ ]*\$\{?GH_TOKEN\}?@")


def test_ac2_token_url_regex_matches_braced_and_bare_forms() -> None:
    unsafe = TOKEN_IN_URL_RE
    assert unsafe.search("https://x-access-token:$GH_TOKEN@github.com/o/r")
    assert unsafe.search("https://x-access-token:${GH_TOKEN}@github.com/o/r")
    assert not unsafe.search("https://github.com/o/r")


def test_ac2_gh_issues_never_clears_credential_helper_or_embeds_token_in_url() -> None:
    skill = _read(".claude/skills/gh-issues/SKILL.md")
    unsafe = re.compile(r'credential\.helper ""|' + TOKEN_IN_URL_RE.pattern)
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


def test_ac8_agent_issue_trace_root_matches_trace_init_script() -> None:
    agent = _read(".claude/agents/issue-tracer.md")
    match = re.search(r"`([\w./-]+)/<[^>]+>/`", agent)
    assert match, "trace root not found in .claude/agents/issue-tracer.md"
    script = _read(".agents/skills/issue-tracer/scripts/trace-init.sh")
    script_root = re.search(r'trace_dir="\$root/([\w./-]+)/\$slug"', script)
    assert script_root, "trace root not found in trace-init.sh"
    assert match.group(1) == script_root.group(1) == ".agents/issue-traces"
    assert ".claude/issue-traces" not in agent


def test_ac9_critic_review_templates_share_one_heading_set() -> None:
    refs = ".agents/skills/issue-tracer/references"
    # The 06 artifact defers to critic-gate.md and carries no second template.
    artifacts = _section(
        _read(f"{refs}/evidence-artifacts.md"), "## `06-critic-review.md`"
    )
    assert "references/critic-gate.md" in artifacts
    assert [_h2(b) for b in _fenced_blocks(artifacts) if _h2(b)] == []
    # Each fallback reuses the template fenced right above it, and every
    # heading it names is one of that template's headings.
    gate = _read(f"{refs}/critic-gate.md")
    parts = gate.split("\n### Fallback Invocation\n")
    assert len(parts) >= 2, "critic-gate fallback parse drifted"
    for before, after in zip(parts, parts[1:]):
        template = _fenced_blocks(before)[-1]
        fallback = after.split("\n### ", 1)[0]
        assert "same headings" in fallback
        named = re.findall(r"`(## [^`]+)`", fallback)
        assert named, "fallback names no heading"
        assert sorted(set(named) - set(_h2(template))) == []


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


GH_ISSUES = ".claude/skills/gh-issues/SKILL.md"
_TOKEN_GUARD = '[ -n "$GH_TOKEN" ] || '


def test_ac2_gh_issues_token_reads_are_guarded() -> None:
    skill = _read(GH_ISSUES)
    hits: list[str] = []
    for lineno, line in enumerate(skill.splitlines(), start=1):
        if "export GH_TOKEN=$(" in line:
            hits.append(f"{lineno}: unconditional export: {line.strip()}")
        if re.search(r"\bnode\b.*(?:openclaw|apiKey)", line):
            hits.append(f"{lineno}: node token read: {line.strip()}")
        for match in re.finditer(r"GH_TOKEN=\$\(", line):
            if not line[: match.start()].endswith(_TOKEN_GUARD):
                hits.append(f"{lineno}: token read not guarded: {line.strip()}")
    assert hits == []
    # Both sub-agent prompts still resolve the token in their SETUP step.
    setups = re.findall(r"^0\. SETUP\b.*?(?=^1\. )", skill, re.M | re.S)
    assert len(setups) == 2, f"expected two sub-agent SETUP steps, got {len(setups)}"
    for setup in setups:
        assert _TOKEN_GUARD + "GH_TOKEN=$(jq " in setup, setup


def _scrub_block() -> str:
    preflight = _section(_read(GH_ISSUES), "## Phase 4 — Pre-flight Checks")
    blocks = [
        b
        for b in re.findall(r"^ *```\n(.*?)^ *```", preflight, re.M | re.S)
        if "remote.origin" in b and "remote.fork" in b
    ]
    assert len(blocks) == 1, "credential scrub block parse drifted"
    return blocks[0]


def test_ac2_gh_issues_scrub_strips_only_userinfo_and_never_retargets() -> None:
    block = _scrub_block()
    assert "{SOURCE_REPO}" not in block and "{PUSH_REPO}" not in block, block
    assert "github.com/" not in block, block
    bash = shutil.which("bash")
    if bash is None or shutil.which("git") is None:
        pytest.skip("bash and git are required to run the scrub block")
    fake = "ghp_FAKEtoken0123456789"
    with tempfile.TemporaryDirectory() as tmp:

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=tmp, capture_output=True, text=True, check=True
            ).stdout

        git("init", "-q")
        git(
            "remote",
            "add",
            "origin",
            f"HTTPS://x-access-token:{fake}@github.com/up/repo.git",
        )
        git("remote", "add", "fork", f"https://{fake}@git.example.com/me/repo.git")
        git(
            "config",
            "--add",
            "remote.fork.url",
            f"https://u:{fake}@github.com/me/repo2.git",
        )
        # A bare `user@` is indistinguishable from a token-only `<token>@`, so it
        # is stripped too (username only, host and path kept).
        git("config", "--add", "remote.fork.url", "https://someuser@github.com/me/plain.git")
        git(
            "config",
            "remote.origin.pushurl",
            f"https://x:{fake}@github.com/up/push.git",
        )
        run = subprocess.run(
            [bash, "-c", block], cwd=tmp, capture_output=True, text=True, check=False
        )
        assert fake not in run.stdout + run.stderr
        assert fake not in (Path(tmp) / ".git" / "config").read_text(encoding="utf-8")
        assert git("config", "--get-all", "remote.origin.url").split() == [
            "HTTPS://github.com/up/repo.git"
        ]
        assert git("config", "--get-all", "remote.origin.pushurl").split() == [
            "https://github.com/up/push.git"
        ]
        assert git("config", "--get-all", "remote.fork.url").split() == [
            "https://git.example.com/me/repo.git",
            "https://github.com/me/repo2.git",
            "https://github.com/me/plain.git",
        ]


def test_ac2_gh_issues_push_credential_helper_is_host_scoped() -> None:
    skill = _read(GH_ISSUES)
    pushes = [
        line for line in skill.splitlines() if re.search(r"\bgit -c .*\bpush\b", line)
    ]
    assert len(pushes) == 2, pushes
    for line in pushes:
        assert "credential.helper" not in line, line
        assert "-c credential.https://github.com.helper= " in line, line
        assert "-c 'credential.https://github.com.helper=!f()" in line, line


def test_ac2_gh_issues_phase1_origin_read_redacts_userinfo() -> None:
    skill = _read(GH_ISSUES)
    reads = re.findall(r"git remote get-url \w+[^`\n]*", skill)
    assert reads, "git remote get-url parse drifted"
    leaks = [
        r
        for r in reads
        if ">/dev/null" not in r
        and "| sed -E 's#^([A-Za-z][A-Za-z0-9+.-]*://)[^/@]*@#\\1#'" not in r
    ]
    assert leaks == []


def _sentences(text: str) -> list[str]:
    return [" ".join(s.split()) for s in re.split(r"(?<=[.:])\s+|\n\d+\. ", text)]


def test_t12_swarm_off_switch_verbs() -> None:
    off, marker = ".claude/session/swarm-off", ".claude/session/swarm-mode.md"
    unswarm = _section(_read(".agents/skills/unswarm/SKILL.md"), "## Steps")
    swarm = _section(_read(".agents/skills/swarm/SKILL.md"), "## Enablement steps")
    creates_off = [
        s for s in _sentences(unswarm) if re.match(r"Create\b", s) and off in s
    ]
    assert creates_off, "/unswarm must create the swarm-off file"
    destructive = re.compile(r"\b(?:delete|remove|rm|edit|untrack)\b", re.I)
    for text in (unswarm, _read(".agents/skills/swarm/SKILL.md")):
        bad = [
            s
            for s in _sentences(text)
            if marker in s
            and destructive.search(s)
            and not re.search(r"\b(?:Do not|never)\b", s)
        ]
        assert bad == [], "a skill tells the agent to delete/edit the tracked marker"
    assert [s for s in _sentences(swarm) if re.search(r"\bdelete it\b", s) and off in s]
    # The off-switch is a file in the clone: it outlives the session.
    for path in (".agents/skills/unswarm/SKILL.md", ".agents/skills/swarm/SKILL.md"):
        text = _read(path)
        assert "current session" not in text, path
    assert "until `/swarm`" in _read(".agents/skills/unswarm/SKILL.md")
    assert "Write this exact file" not in _read(".agents/skills/swarm/SKILL.md")


def test_ship_names_no_feat_branch_literal() -> None:
    hits = [
        f"{path.relative_to(REPO).as_posix()}:{lineno}"
        for path in sorted((REPO / ".claude/skills/ship").rglob("*"))
        if path.is_file()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "feat/" in line
    ]
    assert hits == []


def test_ac1_issue_tracer_pr_template_publishes_no_h1() -> None:
    canonical = REPO / ".agents/skills/issue-tracer/assets/pr-template.md"
    visible = re.sub(
        r"<!--.*?-->", "", canonical.read_text(encoding="utf-8"), flags=re.S
    )
    assert re.findall(r"^# .*$", visible, re.M) == []
