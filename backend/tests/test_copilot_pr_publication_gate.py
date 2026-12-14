"""Copilot `pr-publication-gate` hook: registration + structured-event gating.

Issue #760 AC13 (from #802 AC3). The live audit found the shipped
registration never fired (``"matcher": "*"`` is not a valid regex, so the
client skips the entry) and that the script parsed the raw stdin text instead
of the structured ``toolArgs.command`` field. No live Copilot client is
available in CI, so these tests replay the client's documented ``preToolUse``
contract (GitHub Copilot hooks reference, ``/copilot/reference/hooks-reference``
and the ``copilot-cli-hooks`` tutorial):

* stdin is a JSON event ``{sessionId, timestamp, cwd, toolName, toolArgs}``;
  ``toolArgs`` is a JSON-encoded string (tutorial) or an object (use-hooks
  example), carrying ``command`` for the ``bash`` / ``powershell`` tools;
* a hook denies by printing ``{"permissionDecision": "deny",
  "permissionDecisionReason": ...}``; a non-zero exit (including ``2``) also
  denies (fail-closed); empty / non-JSON stdout with exit 0 falls through;
* ``matcher`` on ``preToolUse`` is compiled as ``^(?:PATTERN)$`` against
  ``toolName`` and an invalid pattern skips the entry entirely.

``_client`` models those rules and an inert "disposable publisher" that only
records the commands the client lets through, so "never reaches the
publisher" is asserted directly. No network and no real ``gh`` are used.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK_JSON = REPO / ".github" / "hooks" / "pr-publication-gate.json"
SCRIPT = REPO / "scripts" / "copilot-pr-publication-gate.py"
TIMEOUT = 60

# Keys documented for a command hook entry (hooks reference, "Command hooks").
DOCUMENTED_COMMAND_KEYS = {
    "type",
    "bash",
    "powershell",
    "command",
    "exec",
    "args",
    "cwd",
    "env",
    "timeoutSec",
    "timeout",
    "matcher",
}

COMPLETE_BODY = (
    "## Summary\n- fix the hook\n\n## Test plan\n- [x] `pytest` -- passed\n"
)
INCOMPLETE_BODY = "## Summary\n- fix the hook\n"


def _event(tool: str, command: str, cwd: Path, *, args_as_string: bool = True) -> dict:
    args = {"command": command, "description": "agent shell call"}
    return {
        "sessionId": "test-session",
        "timestamp": 1704614600000,
        "cwd": str(cwd),
        "toolName": tool,
        "toolArgs": json.dumps(args) if args_as_string else args,
    }


def _run_hook(stdin: str, argv: list[str] | None = None, cwd: Path = REPO, env=None):
    return subprocess.run(
        argv or [sys.executable, str(SCRIPT)],
        input=stdin,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT,
        env=env,
    )


def _verdict(proc: subprocess.CompletedProcess) -> tuple[str, dict | None]:
    """Apply the documented client rules to one hook invocation."""
    lines = [
        ln
        for ln in proc.stdout.splitlines()
        if not (ln.strip().startswith("{") and '"type": "progress"' in ln)
    ]
    text = "\n".join(lines).strip()
    output = None
    if text:
        try:
            output = json.loads(text)
        except ValueError:
            output = None
    if proc.returncode != 0:
        return "deny", output
    if isinstance(output, dict) and output.get("permissionDecision") in ("deny", "ask"):
        return "deny", output
    return "allow", output


class _Client:
    """Inert publisher behind the hook: records only allowed shell commands."""

    def __init__(self) -> None:
        self.published: list[str] = []

    def run_tool(self, event: dict) -> tuple[str, dict | None, subprocess.CompletedProcess]:
        proc = _run_hook(json.dumps(event))
        verdict, output = _verdict(proc)
        if verdict == "allow":
            args = event["toolArgs"]
            args = json.loads(args) if isinstance(args, str) else args
            self.published.append(args.get("command", ""))
        return verdict, output, proc


def _assert_denied_before_publisher(client: _Client, event: dict, needle: str) -> dict:
    verdict, output, proc = client.run_tool(event)
    assert verdict == "deny", proc
    assert proc.returncode == 2, proc
    assert client.published == []
    # The documented decision-control output, with a reason for the agent.
    assert isinstance(output, dict), proc.stdout
    assert output["permissionDecision"] == "deny"
    assert needle in output["permissionDecisionReason"]
    return output


# -- unrelated work proceeds ---------------------------------------------------


def test_unrelated_bash_command_proceeds(tmp_path):
    client = _Client()
    verdict, output, proc = client.run_tool(_event("bash", "git status", tmp_path))
    assert verdict == "allow", proc
    assert client.published == ["git status"]


def test_unrelated_powershell_event_proceeds(tmp_path):
    client = _Client()
    event = _event("powershell", "Get-ChildItem -Force", tmp_path)
    verdict, _, proc = client.run_tool(event)
    assert verdict == "allow", proc
    assert client.published == ["Get-ChildItem -Force"]


@pytest.mark.parametrize("tool", ["edit", "view", "create"])
def test_non_shell_tool_mentioning_gh_pr_create_proceeds(tmp_path, tool):
    """Only the bash / powershell tools are gated, even with a `command` key."""
    event = {
        "sessionId": "s",
        "timestamp": 1,
        "cwd": str(tmp_path),
        "toolName": tool,
        "toolArgs": json.dumps(
            {"path": "notes.md", "command": "gh pr create --body junk"}
        ),
    }
    verdict, _, proc = _Client().run_tool(event)
    assert verdict == "allow", proc
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""


# -- publication proposals -----------------------------------------------------


@pytest.mark.parametrize("args_as_string", [True, False])
def test_complete_body_proposal_proceeds(tmp_path, args_as_string):
    client = _Client()
    command = f"gh pr create --draft --base master --body {shlex.quote(COMPLETE_BODY)}"
    event = _event("bash", command, tmp_path, args_as_string=args_as_string)
    verdict, _, proc = client.run_tool(event)
    assert verdict == "allow", proc
    assert client.published == [command]


@pytest.mark.parametrize("tool", ["bash", "powershell"])
def test_incomplete_body_is_denied_and_never_reaches_publisher(tmp_path, tool):
    command = f"gh pr create --draft --body {shlex.quote(INCOMPLETE_BODY)}"
    _assert_denied_before_publisher(_Client(), _event(tool, command, tmp_path), "## Test plan")


def test_body_file_relative_to_event_cwd(tmp_path):
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "bad.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    client = _Client()
    ok = _event("powershell", "gh pr edit 42 --body-file pr.md", tmp_path)
    verdict, _, proc = client.run_tool(ok)
    assert verdict == "allow", proc
    assert client.published == ["gh pr edit 42 --body-file pr.md"]

    bad_client = _Client()
    bad = _event("bash", "gh pr create -F bad.md", tmp_path)
    _assert_denied_before_publisher(bad_client, bad, "## Test plan")


def test_missing_body_is_denied(tmp_path):
    _assert_denied_before_publisher(
        _Client(), _event("bash", "gh pr create --fill", tmp_path), "could not find a PR body"
    )


def test_closing_body_requires_closure_evidence_section(tmp_path):
    body = COMPLETE_BODY + "\nCloses #760\n"
    command = f"gh pr create --body {shlex.quote(body)}"
    _assert_denied_before_publisher(
        _Client(), _event("bash", command, tmp_path), "## Closure evidence"
    )
    full = body + "\n## Closure evidence\nClosure evidence: backend/tests/test_x.py\n"
    client = _Client()
    verdict, _, proc = client.run_tool(
        _event("bash", f"gh pr create --body {shlex.quote(full)}", tmp_path)
    )
    assert verdict == "allow", proc


def test_gh_pr_ready_proceeds(tmp_path):
    verdict, _, proc = _Client().run_tool(_event("bash", "gh pr ready 42", tmp_path))
    assert verdict == "allow", proc


def test_non_json_stdin_falls_back_to_raw_command():
    proc = _run_hook(f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}")
    verdict, output = _verdict(proc)
    assert verdict == "deny"
    assert output and output["permissionDecision"] == "deny"
    assert _verdict(_run_hook("git status"))[0] == "allow"


# -- registration --------------------------------------------------------------


def _entries() -> list[dict]:
    config = json.loads(HOOK_JSON.read_text(encoding="utf-8"))
    assert config["version"] == 1
    assert set(config) <= {"version", "hooks", "disableAllHooks"}
    assert config.get("disableAllHooks") is not True
    entries = config["hooks"]["preToolUse"]
    assert isinstance(entries, list) and len(entries) == 1
    return entries


def test_registration_uses_documented_keys_and_fires_for_shell_tools():
    (entry,) = _entries()
    assert set(entry) <= DOCUMENTED_COMMAND_KEYS, set(entry) - DOCUMENTED_COMMAND_KEYS
    assert entry.get("type", "command") == "command"
    assert isinstance(entry.get("bash"), str) and entry["bash"].strip()
    assert isinstance(entry.get("powershell"), str) and entry["powershell"].strip()
    for field in ("bash", "powershell"):
        assert "scripts/copilot-pr-publication-gate.py" in entry[field]
    # The client compiles matcher as ^(?:PATTERN)$ against toolName and skips
    # the entry when the pattern is invalid (the shipped "*" was).
    if "matcher" in entry:
        pattern = re.compile(f"^(?:{entry['matcher']})$")
        assert pattern.match("bash") and pattern.match("powershell")
    # Timeouts are fail-open; keep a bounded but non-trivial budget.
    assert 5 <= entry.get("timeoutSec", 30) <= 60


def _registration_cwd(entry: dict) -> Path:
    cwd = entry.get("cwd")
    if not cwd:
        return REPO
    path = Path(cwd)
    return path if path.is_absolute() else REPO / path


def test_registered_bash_command_is_wired_to_the_gate(tmp_path):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    (entry,) = _entries()
    env = {**os.environ}
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    run_cwd = _registration_cwd(entry)

    command = f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"
    proc = _run_hook(
        json.dumps(_event("bash", command, tmp_path)), [bash, "-c", entry["bash"]], run_cwd, env
    )
    verdict, output = _verdict(proc)
    assert verdict == "deny", proc
    assert output and output["permissionDecision"] == "deny", proc.stdout

    proc = _run_hook(
        json.dumps(_event("bash", "git status", tmp_path)), [bash, "-c", entry["bash"]], run_cwd, env
    )
    assert _verdict(proc)[0] == "allow", proc
    assert proc.returncode == 0


def test_registered_powershell_command_is_wired_to_the_gate(tmp_path):
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if pwsh is None:
        pytest.skip("PowerShell not available")
    (entry,) = _entries()
    env = {**os.environ}
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    command = f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"
    proc = _run_hook(
        json.dumps(_event("powershell", command, tmp_path)),
        [pwsh, "-NoProfile", "-Command", entry["powershell"]],
        _registration_cwd(entry),
        env,
    )
    verdict, output = _verdict(proc)
    assert verdict == "deny", proc
    assert output and output["permissionDecision"] == "deny", proc.stdout


# -- body flags are scoped to the gh pr invocation ------------------------------


def _assert_allowed(event: dict) -> None:
    client = _Client()
    verdict, _, proc = client.run_tool(event)
    assert verdict == "allow", proc
    assert client.published == [json.loads(event["toolArgs"])["command"]]


def test_body_flag_of_an_earlier_command_is_not_the_pr_body(tmp_path):
    """`git checkout -b feat` must not be read as `gh pr create -b feat`."""
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(
        _event("bash", "git checkout -b feat && gh pr create --body-file ok.md", tmp_path)
    )


def test_body_file_of_an_earlier_command_does_not_satisfy_the_gate(tmp_path):
    """`git commit -F ok.md` must not stand in for the gh pr body."""
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    command = "git commit -F ok.md && gh pr create --body junk"
    _assert_denied_before_publisher(
        _Client(), _event("bash", command, tmp_path), "## Summary"
    )


def test_last_body_flag_wins(tmp_path):
    command = f"gh pr create --body {shlex.quote(COMPLETE_BODY)} --body junk"
    _assert_denied_before_publisher(
        _Client(), _event("bash", command, tmp_path), "## Summary"
    )
    good_last = f"gh pr create --body junk --body {shlex.quote(COMPLETE_BODY)}"
    _assert_allowed(_event("bash", good_last, tmp_path))


@pytest.mark.parametrize("sep", [" && ", " || ", "; ", " | ", " & ", "\n"])
def test_every_chained_gh_pr_invocation_is_gated(tmp_path, sep):
    command = (
        f"gh pr create --body {shlex.quote(COMPLETE_BODY)}{sep}gh pr edit 1 --body junk"
    )
    _assert_denied_before_publisher(
        _Client(), _event("bash", command, tmp_path), "## Summary"
    )


def test_global_flags_before_pr_are_still_gated(tmp_path):
    for command in (
        "gh -R o/r pr create --body junk",
        "gh --repo o/r pr edit 3 --body junk",
        "gh --repo=o/r pr new --body junk",
    ):
        _assert_denied_before_publisher(
            _Client(), _event("bash", command, tmp_path), "## Summary"
        )
    good = f"gh -R o/r pr create --body {shlex.quote(COMPLETE_BODY)}"
    _assert_allowed(_event("bash", good, tmp_path))


@pytest.mark.parametrize(
    "body",
    [
        "### Summary\n- x\n\n### Test plan\n- y\n",
        "See ## Summary and ## Test plan below.\n",
        "## Summary of changes\n## Test planning\n",
    ],
)
def test_sections_must_be_line_anchored_h2_headings(tmp_path, body):
    command = f"gh pr create --body {shlex.quote(body)}"
    _assert_denied_before_publisher(
        _Client(), _event("bash", command, tmp_path), "## Summary"
    )


def test_heading_with_trailing_whitespace_satisfies_the_gate(tmp_path):
    body = "## Summary  \n- x\n\n## Test plan\t\n- y\n"
    _assert_allowed(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))


# -- body-less edits and broken interpreters ----------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "gh pr edit 5 --add-label bug",
        "gh pr edit 5 --title 'fix: x'",
        "gh -R o/r pr edit 5 --add-reviewer someone",
        "git fetch && gh pr edit 5 --remove-label wip",
    ],
)
def test_gh_pr_edit_without_a_body_flag_proceeds(tmp_path, command):
    """Title/label/reviewer edits leave the published body unchanged."""
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command,needle",
    [
        ("gh pr edit 5 --title 'fix: x' --body junk", "## Summary"),
        ("gh pr edit 5 --add-label bug --body-file -", "stdin"),
        ("gh pr create --title 'fix: x'", "could not find a PR body"),
        ("gh pr new --title t", "could not find a PR body"),
        ("gh pr edit 5 --add-label bug && gh pr create --body junk", "## Summary"),
    ],
)
def test_body_less_edit_exemption_is_narrow(tmp_path, command, needle):
    """Only `edit` may omit the body; `create` and its alias `new` may not."""
    _assert_denied_before_publisher(_Client(), _event("bash", command, tmp_path), needle)


def _fake_interpreter(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _run_registered_bash(entry: dict, event: dict, path: str):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    env = {**os.environ, "PATH": path}
    return _run_hook(json.dumps(event), [bash, "-c", entry["bash"]], _registration_cwd(entry), env)


def test_registered_bash_command_lets_calls_through_when_no_python_works(tmp_path):
    """A stub `python3` (macOS CLT shim) or a Python 2 `python` must not deny every tool."""
    (entry,) = _entries()
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    _fake_interpreter(stubs, "python3", "exit 9")
    _fake_interpreter(stubs, "python", 'echo "SyntaxError: invalid syntax" >&2; exit 1')
    for command in ("git status", f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"):
        proc = _run_registered_bash(entry, _event("bash", command, tmp_path), str(stubs))
        assert proc.returncode == 0, proc
        assert proc.stdout.strip() == "", proc.stdout
        assert _verdict(proc)[0] == "allow"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell-script stubs and symlinks")
def test_registered_bash_command_skips_a_stub_and_uses_a_working_python(tmp_path):
    (entry,) = _entries()
    bins = tmp_path / "bins"
    bins.mkdir()
    _fake_interpreter(bins, "python3", "exit 9")
    (bins / "python").symlink_to(sys.executable)
    command = f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"
    proc = _run_registered_bash(entry, _event("bash", command, tmp_path), str(bins))
    verdict, output = _verdict(proc)
    assert verdict == "deny", proc
    assert output and output["permissionDecision"] == "deny", proc.stdout


@pytest.mark.parametrize(
    "tail",
    ["git checkout -b feat", "git commit -F junk.md", "git commit -b junk"],
)
def test_body_flag_of_a_later_command_is_not_the_pr_body(tmp_path, tail):
    """Segmenting: flags after `&&` belong to the next command, not to gh."""
    _assert_allowed(
        _event("bash", f"gh pr create --body {shlex.quote(COMPLETE_BODY)} && {tail}", tmp_path)
    )


def test_comment_ends_at_the_newline(tmp_path):
    """A `#` comment must not swallow the next line's command boundary."""
    command = f"gh pr create --body {shlex.quote(COMPLETE_BODY)} # note\ngit checkout -b feat"
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command,needle",
    [("gh pr edit 5 -bjunk", "## Summary"), ("gh pr create -Fbad.md", "## Test plan")],
)
def test_attached_short_body_flags_are_gated(tmp_path, command, needle):
    (tmp_path / "bad.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    _assert_denied_before_publisher(_Client(), _event("bash", command, tmp_path), needle)


def test_attached_short_body_flag_with_complete_body_proceeds(tmp_path):
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("bash", "gh pr create -Fok.md", tmp_path))
    _assert_allowed(_event("bash", f"gh pr edit 5 -b{shlex.quote(COMPLETE_BODY)}", tmp_path))


# -- PR #1306 review fixes: one regression per bypass / false deny ---------------


def _deny_reason(event: dict) -> str:
    client = _Client()
    verdict, output, proc = client.run_tool(event)
    assert verdict == "deny", proc
    assert proc.returncode == 2, proc
    assert client.published == []
    assert isinstance(output, dict), proc.stdout
    return output["permissionDecisionReason"]


GOOD_Q = shlex.quote(COMPLETE_BODY)


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", "gh pr edit 5 --title x \\\n  --body junk"),
        ("bash", "gh pr edit 5 --title x \\\r\n  --body junk"),
        ("powershell", "gh pr edit 5 --title x `\n  --body junk"),
        # A `\`+newline inside double quotes is removed, so the heading
        # line break it hides is really gone.
        ("bash", 'gh pr create --body "## Summary\nx\\\n## Test plan\ny"'),
        ("bash", 'gh pr create --body "## Summary\nx\\\r\n## Test plan\ny"'),
        ("powershell", "gh pr edit 5 --title x`\n--body junk"),
        ("bash", "# note\ngh pr create --body junk"),
    ],
)
def test_line_continuation_does_not_end_the_command(tmp_path, tool, command):
    """F1: `\\` / backtick + newline continues the same gh invocation."""
    assert "## Test plan" in _deny_reason(_event(tool, command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", f"gh pr create --title x \\\n  --body {GOOD_Q}"),
        ("bash", "gh pr create \\\n  --title t \\\n  --body-file ok.md"),
        ("powershell", f"gh pr create --title x `\n  --body {GOOD_Q}"),
    ],
)
def test_line_continued_complete_proposal_proceeds(tmp_path, tool, command):
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event(tool, command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", "gh.exe pr create --body junk"),
        ("powershell", "gh.exe pr create --body junk"),
        ("powershell", "GH.EXE pr edit 5 --body junk"),
        ("powershell", "& 'C:\\Program Files\\GitHub CLI\\gh.exe' pr create --body junk"),
        ("bash", "/usr/local/bin/gh pr create --body junk"),
    ],
)
def test_gh_is_matched_by_basename_with_optional_exe(tmp_path, tool, command):
    """F2: `gh.exe` and path-qualified gh are gated like `gh`."""
    assert "## Summary" in _deny_reason(_event(tool, command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", f"/usr/local/bin/gh pr create --body {GOOD_Q}"),
        ("powershell", f"gh.exe pr create --body {GOOD_Q}"),
        ("powershell", "& 'C:\\Program Files\\GitHub CLI\\gh.exe' pr create --body-file ok.md"),
        ("bash", "ghost pr create --body junk"),
    ],
)
def test_path_qualified_gh_with_complete_body_proceeds(tmp_path, tool, command):
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event(tool, command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        f"gh pr create --body {GOOD_Q} --title ';' --body bad",
        'gh pr edit 5 --title "&" --body junk',
        "gh pr edit 5 --title '|' --body junk",
        f"(gh pr create --body junk); echo -b {GOOD_Q}",
    ],
)
def test_quoted_separators_and_parentheses_are_parsed_like_the_shell(tmp_path, command):
    """F3: only unquoted operators end a command; `(` / `)` are boundaries."""
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


def test_quoted_separator_in_title_with_complete_body_proceeds(tmp_path):
    _assert_allowed(
        _event("bash", f"gh pr create --title \"a; b & c\" --body {GOOD_Q}", tmp_path)
    )


@pytest.mark.parametrize(
    "command",
    [
        "gh pr -R o/r create --body junk",
        "gh pr --repo=o/r edit 5 --body junk",
        "gh pr --repo o/r new --body junk",
    ],
)
def test_flags_between_pr_and_the_subcommand_are_skipped(tmp_path, command):
    """F4: `-R/--repo` is a persistent flag on `gh pr`."""
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


def test_flags_between_pr_and_the_subcommand_with_complete_body_proceed(tmp_path):
    _assert_allowed(_event("bash", f"gh pr -R o/r create --body {GOOD_Q}", tmp_path))
    _assert_allowed(_event("bash", "gh pr --repo o/r edit 5 --add-label bug", tmp_path))


def _nest(command: str, levels: int) -> str:
    for _ in range(levels):
        command = f"bash -c {shlex.quote(command)}"
    return command


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", 'bash -c "gh -R o/r pr create --body junk"'),
        ("bash", "bash -lc 'gh pr edit 5 --body junk'"),
        ("bash", "sudo sh -c 'gh pr create --body junk'"),
        ("bash", 'pwsh -NoProfile -Command "gh pr edit 5 --body junk"'),
        ("powershell", "powershell.exe -c 'gh -R o/r pr create --body junk'"),
        ("bash", _nest("gh -R o/r pr create --body junk", 3)),
    ],
)
def test_nested_shell_commands_are_gated_recursively(tmp_path, tool, command):
    """F5: `bash -c CMD` / `pwsh -Command CMD` bodies are gated, flags included."""
    assert "## Summary" in _deny_reason(_event(tool, command, tmp_path))


def test_nesting_beyond_the_depth_limit_falls_back_to_the_raw_match(tmp_path):
    assert "cannot parse" in _deny_reason(
        _event("bash", _nest("gh pr create --body junk", 4), tmp_path)
    )


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", 'bash -c "gh pr create --body-file ok.md"'),
        ("powershell", "pwsh -Command 'gh pr create --body-file ok.md'"),
        ("bash", _nest("gh pr create --body-file ok.md", 3)),
        ("bash", "bash -c 'echo hi' && git status"),
    ],
)
def test_nested_shell_with_complete_body_proceeds(tmp_path, tool, command):
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event(tool, command, tmp_path))


def test_hash_inside_a_word_is_not_a_comment(tmp_path):
    """F6: `#` starts a comment only at the start of a word."""
    command = "gh pr edit 5 --add-label wip#2 --body junk"
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))
    (tmp_path / "pr#1.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("bash", "gh pr create --body-file pr#1.md", tmp_path))


@pytest.mark.parametrize(
    "command,needle",
    [
        ("gh pr create --body-file nope.md", "does not exist"),
        ("gh pr create -F sub", "not a regular file"),
        ("gh pr create --body-file - <<'EOF'\n## Summary\nEOF", "stdin"),
        ('gh pr create --body "$BODY"', "variable or command substitution"),
        ("gh pr create --body $(cat ok.md)", "variable or command substitution"),
    ],
)
def test_uninspectable_bodies_are_denied_with_a_specific_reason(tmp_path, command, needle):
    """F7(a): say why the body could not be inspected."""
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    assert needle in _deny_reason(_event("bash", command, tmp_path))


def test_unreadable_body_file_is_denied(monkeypatch, capsys, tmp_path):
    """An OSError while reading the body file denies instead of crashing or allowing."""
    import io

    gate = _load_gate()
    body = tmp_path / "ok.md"
    body.write_text(COMPLETE_BODY, encoding="utf-8")
    real_open = Path.open

    def flaky_open(self, *args, **kwargs):
        if self.name == "ok.md":
            raise PermissionError("synthetic read failure")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    event = json.dumps(
        {"toolName": "bash", "cwd": str(tmp_path), "toolArgs": {"command": "gh pr create -F ok.md"}}
    )
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(event.encode("utf-8"))))
    assert gate.main() == 2
    reason = json.loads(capsys.readouterr().out)["permissionDecisionReason"]
    assert "could not be read" in reason and "synthetic read failure" in reason


def test_headings_only_inside_an_html_comment_do_not_count(tmp_path):
    """A hidden `<!-- ## Test plan -->` is not a rendered section."""
    body = "## Summary\n- fix\n\n<!--\n## Test plan\n- [x] pytest\n-->\n"
    command = f"gh pr create --body {shlex.quote(body)}"
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))
    unterminated = "## Summary\n- fix\n\n<!--\n## Test plan\n- [x] pytest\n"
    command = f"gh pr create --body {shlex.quote(unterminated)}"
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))


def test_text_right_after_an_html_comment_is_not_a_heading(tmp_path):
    """GitHub renders `<!-- -->## X` as raw HTML, not as a heading."""
    body = "<!-- -->## Summary\n- fix\n<!-- -->## Test plan\n- [x] pytest\n"
    reason = _deny_reason(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))
    assert "## Summary" in reason and "## Test plan" in reason


@pytest.mark.parametrize(
    "fence",
    ["```", "```md", "~~~", "  ````"],
)
def test_headings_only_inside_fenced_code_do_not_count(tmp_path, fence):
    closer = fence.strip().rstrip("md")
    # No list before the fence: after `- fix` an indented fence belongs to
    # the list item, which the column-0 heading would end.
    body = f"## Summary\nfix\n\n{fence}\n## Test plan\n- [x] pytest\n{closer}\n"
    command = f"gh pr create --body {shlex.quote(body)}"
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))
    unclosed = f"## Summary\nfix\n\n{fence}\n## Test plan\n"
    command = f"gh pr create --body {shlex.quote(unclosed)}"
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "opener, closer",
    [("```", "```"), ("```md", "```"), ("~~~", "~~~"), ("  ````", "````")],
)
def test_a_closed_fence_stops_hiding_the_headings_after_it(tmp_path, opener, closer):
    body = f"## Summary\n- fix\n\n{opener}\n## Test plan\n{closer}\n## Test plan\n- [x] pytest\n"
    _assert_allowed(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))


@pytest.mark.parametrize(
    "opener, inner",
    [("````", "```"), ("```", "~~~"), ("~~~", "```")],
)
def test_a_shorter_or_different_closer_does_not_end_the_fence(tmp_path, opener, inner):
    body = f"## Summary\n- fix\n\n{opener}\n{inner}\n## Test plan\n- [x] pytest\n{opener}\n"
    reason = _deny_reason(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))
    assert "## Test plan" in reason


def test_backtick_in_a_fence_info_string_does_not_open_a_fence(tmp_path):
    """````a`b` is paragraph text, so the `<!--` after it hides the headings."""
    body = "```a`b\n<!--\n```\n## Summary\n## Test plan\n-->\n"
    reason = _deny_reason(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))
    assert "## Summary" in reason and "## Test plan" in reason


_S = "## Summary\n- fix\n\n"
_T = "## Test plan\n- [x] pytest\n"


@pytest.mark.parametrize(
    "body",
    [
        _S + "- Run:\n- ```bash\n  pytest\n  ```\n" + _T,
        _S + "1. ```bash\n   pytest\n   ```\n" + _T,
        _S + "1. Run:\n   ```\n   x\n    ```\n" + _T,
        _S + "Strips `<!--` comments.\n" + _T,
        _S + "use a <!-- marker\n" + _T,
        _S + "<!-->\n" + _T,
        _S + "<!--->\n" + _T,
        _S + "- ```\n## Test plan\n- x\n```\n",
        _S + "1. ```\n## Test plan\n- x\n",
        _S + "- ```bash\n  pytest\nmore text\n" + _T,
        _S + "- ~~~ not a fence\n" + _T,
        _S + "- ~~~deprecated~~~ flag\n" + _T,
        _S + "* ``` inline\n" + _T,
        _S + "para\n- ```\n" + _T,
        _S + "-     ```\n" + _T,
        _S + "-    ~~~\n" + _T,
        _S + "1. ```\n   x\n       ```\n" + _T,
        _S + "- ```\n  x\n- ```\n" + _T,
        _S + "text <!--\n## Test plan\n-->\n",
        _S + "- ```make\n\tx\n  ```\n" + _T,
        _S + "- ```\n\tcmd\n  ```\nok\n" + _T,
        "## Summary\nx\n- ```\n\n  <!--\n## Test plan\n  ```\n",
        "## Summary\nx\n1) ```\n   <!--\n## Test plan\n```\n",
        "## Summary\nx\n```\n<!--\n```\n## Test plan\n",
    ],
    ids=[
        "list-fence",
        "numbered-list-fence",
        "indented-closer",
        "inline-code",
        "mid-line",
        "empty",
        "dash",
        "item-ends-at-heading",
        "numbered-item-ends-at-heading",
        "item-ends-at-text",
        "tilde-not-a-fence",
        "tilde-inline-run",
        "star-inline-fence-text",
        "paragraph-then-list-fence",
        "five-spaces-is-indented-code",
        "four-spaces-tilde-fence",
        "indented-code-is-not-a-closer",
        "next-item-ends-fence",
        "mid-line-comment-cannot-span-heading",
        "tab-indented-code-stays-in-item-fence",
        "tab-indented-code-then-text",
        "blank-line-stays-in-item-fence",
        "paren-numbered-list-fence",
        "comment-opener-inside-fence",
    ],
)
def test_commonmark_rendered_headings_are_not_falsely_denied(tmp_path, body):
    _assert_allowed(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))


@pytest.mark.parametrize(
    "body, missing",
    [
        (_S + "```\n" + _T, "## Test plan"),
        (_S + "- ```\n  ## Test plan\n", "## Test plan"),
        (_S + "- ```\n  ## Test plan\n  ```\n", "## Test plan"),
        (_S + "- ```\nx\n```\n" + _T, "## Test plan"),
        # A tab after the marker puts the item content at column 4, so the
        # 2-space line ends the item and the 2-space fence is top-level.
        (_S + "-\t```\n  x\n  ```\n" + _T, "## Test plan"),
        ("<!--\n## Summary\n-->\n" + _T, "## Summary"),
        (_S + "<!-- x -->## Test plan\n- x\n", "## Test plan"),
        ("<!--\n" + _S + _T, "## Summary"),
        (_S + "<!-- x\n" + _T, "## Test plan"),
        # Not after the list item in _S: there CommonMark reads the indented
        # line as part of the item, which ends at the heading.
        ("## Summary\nfix\n\n  <!-- x\n" + _T, "## Test plan"),
    ],
)
def test_hidden_headings_are_still_denied_after_the_commonmark_alignment(tmp_path, body, missing):
    reason = _deny_reason(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))
    assert missing in reason


def test_real_headings_around_fenced_code_are_allowed(tmp_path):
    body = COMPLETE_BODY + "\n```md\n## Not a section\n```\n"
    _assert_allowed(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))


def test_real_headings_with_an_unrelated_html_comment_are_allowed(tmp_path):
    body = "<!-- reviewer note -->\n" + COMPLETE_BODY + "<!-- trailing -->\n"
    _assert_allowed(_event("bash", f"gh pr create --body {shlex.quote(body)}", tmp_path))


def test_powershell_variable_body_is_denied_with_a_specific_reason(tmp_path):
    reason = _deny_reason(_event("powershell", "$b = 'x'; gh pr create --body $b", tmp_path))
    assert "variable or command substitution" in reason


@pytest.mark.parametrize(
    "command",
    [
        "printf bad > pr.md && gh pr create -F pr.md",
        "cat > pr.md <<'EOF'\n## Summary\nEOF\ngh pr create --body-file pr.md",
        "cp other.md ./pr.md; gh pr edit 5 --body-file=pr.md",
    ],
)
def test_body_file_written_earlier_in_the_same_call_is_denied(tmp_path, command):
    """F7(b): the gate reads the file before the call runs."""
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    assert "separate tool call" in _deny_reason(_event("bash", command, tmp_path))


def test_body_file_not_touched_earlier_proceeds(tmp_path):
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(
        _event("bash", "git fetch origin && gh pr create -F pr.md && echo done > log.txt", tmp_path)
    )


def test_earlier_cd_is_followed_for_a_relative_body_file(tmp_path):
    """F7(c): a literal `cd DIR` changes where the body file is read from."""
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "pr.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    assert "## Test plan" in _deny_reason(
        _event("bash", "cd sub && gh pr create -F pr.md", tmp_path)
    )
    (tmp_path / "ok").mkdir()
    (tmp_path / "ok" / "body.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("bash", "cd ok && gh pr create -F body.md", tmp_path))
    _assert_allowed(
        _event("powershell", "Set-Location -Path ok; gh pr create --body-file body.md", tmp_path)
    )


@pytest.mark.parametrize(
    "command",
    [
        "cd $REPO && gh pr create -F pr.md",
        "cd ~/repo && gh pr create -F pr.md",
        "cd - && gh pr create -F pr.md",
        "cd && gh pr create -F pr.md",
        "pushd sub && popd && gh pr create -F pr.md",
    ],
)
def test_unresolvable_cd_before_a_relative_body_file_is_denied(tmp_path, command):
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    assert "cannot resolve" in _deny_reason(_event("bash", command, tmp_path))


def test_unresolvable_cd_with_an_absolute_body_file_proceeds(tmp_path):
    body = tmp_path / "pr.md"
    body.write_text(COMPLETE_BODY, encoding="utf-8")
    command = f"cd $REPO && gh pr create --body-file {shlex.quote(str(body))}"
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize("tool", ["bash", "powershell"])
def test_crlf_bodies_satisfy_the_gate(tmp_path, tool):
    """F8: a CRLF body has the same headings as its LF form."""
    crlf = COMPLETE_BODY.replace("\n", "\r\n")
    _assert_allowed(_event(tool, f"gh pr create --body '{crlf}'", tmp_path))
    (tmp_path / "crlf.md").write_bytes(crlf.encode("utf-8"))
    _assert_allowed(_event(tool, "gh pr create --body-file crlf.md", tmp_path))
    assert "## Test plan" in _deny_reason(
        _event(tool, "gh pr create --body '" + INCOMPLETE_BODY.replace("\n", "\r\n") + "'", tmp_path)
    )


def test_powershell_backtick_n_body_is_denied_with_a_here_string_hint(tmp_path):
    command = 'gh pr create --body "## Summary`nx`n`n## Test plan`ny"'
    reason = _deny_reason(_event("powershell", command, tmp_path))
    assert "here-string" in reason and "`n" in reason


def test_powershell_here_string_body_proceeds(tmp_path):
    _assert_allowed(
        _event("powershell", f"gh pr create --body @'\n{COMPLETE_BODY}'@", tmp_path)
    )


def test_powershell_backslash_paths_are_not_escapes(tmp_path):
    """N1: `\\` is a literal character in PowerShell, so `d\\pr.md` keeps it."""
    if os.name == "nt":
        (tmp_path / "d").mkdir()
        (tmp_path / "d" / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    else:  # POSIX gh reads the literal file name `d\pr.md`.
        (tmp_path / "d\\pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("powershell", "gh pr create --body-file d\\pr.md", tmp_path))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_fifo_body_file_is_denied_without_blocking(tmp_path):
    """F10: a FIFO would block the read past the fail-open hook timeout."""
    os.mkfifo(tmp_path / "fifo")
    event = _event("bash", "gh pr create -F fifo", tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        timeout=10,
    )
    verdict, output = _verdict(proc)
    assert verdict == "deny", proc
    assert output and "not a regular file" in output["permissionDecisionReason"]


def test_oversized_body_file_is_denied(tmp_path):
    (tmp_path / "big.md").write_text(COMPLETE_BODY + "x" * (300 * 1024), encoding="utf-8")
    assert "larger than" in _deny_reason(_event("bash", "gh pr create -F big.md", tmp_path))


# -- contract drift: gate sections == commit-pr template --------------------------


def test_gate_sections_match_the_commit_pr_template():
    """F35: the gate's required headings are the commit-pr template's H2s."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("copilot_pr_publication_gate", SCRIPT)
    assert spec and spec.loader
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)

    skill = (REPO / ".agents" / "skills" / "commit-pr" / "SKILL.md").read_text(encoding="utf-8")
    section = skill.split("\n## PR Body Template\n", 1)[1]
    template = section.split("```md\n", 1)[1].split("\n```", 1)[0]
    headings = [ln.rstrip() for ln in template.splitlines() if ln.startswith("## ")]
    assert "## Review follow-up" in headings
    expected = tuple(h for h in headings if h != "## Review follow-up")
    assert gate.REQUIRED_SECTIONS + (gate.CLOSURE_SECTION,) == expected


# -- PowerShell registration: allow path and broken interpreters (F12) ------------


def _run_registered_powershell(entry: dict, event: dict, path: str):
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if pwsh is None:
        pytest.skip("PowerShell not available")
    env = {**os.environ, "PATH": path}
    return _run_hook(
        json.dumps(event),
        [pwsh, "-NoProfile", "-Command", entry["powershell"]],
        _registration_cwd(entry),
        env,
    )


def test_registered_powershell_command_allows_a_complete_body(tmp_path):
    (entry,) = _entries()
    path = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
    command = f"gh pr create --body {shlex.quote(COMPLETE_BODY)}"
    proc = _run_registered_powershell(entry, _event("powershell", command, tmp_path), path)
    assert proc.returncode == 0, proc
    assert proc.stdout.strip() == "", proc.stdout
    assert _verdict(proc)[0] == "allow"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell-script interpreter stubs")
def test_registered_powershell_command_lets_calls_through_when_no_python_works(tmp_path):
    """Mirror of the bash case: stub `python` / `py` must not deny every tool."""
    (entry,) = _entries()
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    _fake_interpreter(stubs, "python", 'echo "SyntaxError: invalid syntax" >&2; exit 1')
    _fake_interpreter(stubs, "py", "exit 9")
    for command in ("git status", f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"):
        proc = _run_registered_powershell(entry, _event("powershell", command, tmp_path), str(stubs))
        assert proc.returncode == 0, proc
        assert proc.stdout.strip() == "", proc.stdout
        assert _verdict(proc)[0] == "allow"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell-script interpreter stubs")
def test_registered_powershell_command_skips_a_stub_and_uses_a_working_python(tmp_path):
    (entry,) = _entries()
    bins = tmp_path / "bins"
    bins.mkdir()
    _fake_interpreter(bins, "python", "exit 9")
    (bins / "py").symlink_to(sys.executable)
    command = f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"
    proc = _run_registered_powershell(entry, _event("powershell", command, tmp_path), str(bins))
    verdict, output = _verdict(proc)
    assert verdict == "deny", proc
    assert output and output["permissionDecision"] == "deny", proc.stdout


# -- PR #1306 round 2: per-segment fallback, heredocs, flag table, cwd ------------


def _load_gate():
    import importlib.util

    spec = importlib.util.spec_from_file_location("copilot_pr_publication_gate_r2", SCRIPT)
    assert spec and spec.loader
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


@pytest.mark.parametrize(
    "command,expected",
    [
        ("gh pr create --body junk", 2),
        ("git status", 0),
        ("echo 'gh -R o/r pr new'", 2),
        ("gh api repos/o/r/pulls -f body=x", 2),
    ],
)
def test_gate_crash_fails_closed_only_for_gh_commands(monkeypatch, capsys, command, expected):
    """A crash denies a command that mentions gh and allows everything else."""
    import io

    gate = _load_gate()

    def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic gate crash")

    monkeypatch.setattr(gate, "_gate", boom)
    event = json.dumps({"toolName": "bash", "cwd": "/", "toolArgs": {"command": command}})
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(event.encode("utf-8"))))
    assert gate.main() == expected
    out = capsys.readouterr().out
    if expected:
        reason = json.loads(out)["permissionDecisionReason"]
        assert "publication gate error" in reason and "synthetic gate crash" in reason
    else:
        assert out == ""


@pytest.mark.parametrize("tool", ["Bash", "BASH", "PowerShell"])
def test_tool_name_is_matched_case_insensitively(tmp_path, tool):
    """G19: a client reporting `Bash` must not bypass the gate."""
    command = f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"
    assert "## Test plan" in _deny_reason(_event(tool, command, tmp_path))


def test_comment_text_is_not_a_body_flag(tmp_path):
    """M11: `# --body '<complete>'` is a comment, so the real body is `junk`."""
    command = f"gh pr create --body junk # --body {GOOD_Q}"
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


def test_redirection_is_split_from_the_body_file_word(tmp_path):
    """M16: `ok.md>out.log` is the file `ok.md` plus a redirection."""
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "bad.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("bash", "gh pr create -F ok.md>out.log", tmp_path))
    assert "## Test plan" in _deny_reason(
        _event("bash", "gh pr create -F bad.md 2>err.log", tmp_path)
    )
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    assert "separate tool call" in _deny_reason(
        _event("bash", "printf bad>pr.md; gh pr create -F pr.md", tmp_path)
    )


def test_nested_powershell_uses_powershell_quoting(tmp_path):
    """M28: `pwsh -Command` content is split with PowerShell rules (`\\` literal)."""
    if os.name == "nt":
        (tmp_path / "d").mkdir()
        (tmp_path / "d" / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    else:
        (tmp_path / "d\\ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(
        _event("bash", "pwsh -Command 'gh pr create --body-file d\\ok.md'", tmp_path)
    )


@pytest.mark.parametrize(
    "command",
    [
        "printf bad > pr.md; bash -c 'gh pr create -F pr.md'",
        "bash -c 'printf bad > pr.md' && gh pr create -F pr.md",
        "sh -c 'bash -c \"cp x.md pr.md\"'; gh pr create -F pr.md",
        "python3 -c \"open('pr.md', 'w').write('bad')\" && gh pr create -F pr.md",
        "python3 -c 'import body_writer' && gh pr create -F pr.md",
        "node -e 'require(\"./w.js\")' && gh pr create -F pr.md",
    ],
)
def test_body_file_touched_by_an_earlier_or_nested_command_is_denied(tmp_path, command):
    """M63 / G3: prior commands reach nested shells and come back out of them."""
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    assert "separate tool call" in _deny_reason(_event("bash", command, tmp_path))


def test_powershell_here_string_with_apostrophe(tmp_path):
    """M05: a here-string ends only at a line starting with `'@`."""
    good = "## Summary\n- it's fixed\n\n## Test plan\n- ran it\n"
    _assert_allowed(_event("powershell", f"gh pr create --body @'\n{good}'@", tmp_path))
    bad = "## Summary\n- it's fixed\n"
    command = f"gh pr create --body @'\n{bad}'@"
    assert "## Test plan" in _deny_reason(_event("powershell", command, tmp_path))


# Q1: a mention of `gh pr create` in data is not a publish.
@pytest.mark.parametrize(
    "command",
    [
        "grep -rn 'gh pr create' .claude/skills",
        "rg -n \"gh pr (create|edit)\" docs",
        "rg \"gh pr edit\" docs/",
        "sed -n '/gh pr create/p' notes.md",
        "git log --grep 'gh pr edit'",
        "git log --grep='gh pr create'",
        "git commit -m 'docs: explain gh pr create usage'",
        "git commit -m 'feat: x' -m 'Follow-up: open with gh pr create'",
        "git add -A && git commit -m 'gate: deny gh pr edit without sections' && git push",
        "echo gh pr create",
        "echo 'gh pr create'",
        "printf '%s\\n' 'gh pr edit 3 --body x'",
        "LC_ALL=C grep -c 'gh pr new' notes.md",
        "gh issue create --title t --body 'please run gh pr create next'",
        "gh issue comment 5 --body 'use gh pr edit 3 --body x'",
        "gh pr comment 5 --body 'please run gh pr edit 5 --body ...'",
        "gh pr view 5 --json body -q .body | grep -c 'gh pr create'",
        "grep -rn 'gh pr create' docs | wc -l",
        "git log --oneline --grep 'gh pr edit' || echo none",
        "# then run gh pr create\nls",
        "ls docs # todo: gh pr create later",
        "cat > notes.md <<'EOF'\nRun gh pr create with a body\nEOF",
        "cat <<EOF > notes.md\nRun gh pr create with a body\nEOF",
        "tee notes.md <<'EOF' >/dev/null\nit's gh pr edit time\nEOF",
        "cat > pr.md <<'EOF'\n## Summary\nUse gh pr create here\n## Test plan\nok\nEOF",
        "cat <<EOF; true\ngh pr create --body bad\nEOF",
        "gh pr create --help",
        "gh pr new -h",
        "gh pr edit --help",
        "gh -R o/r pr create -dh",
        "grep -q 'gh pr create' notes.md || bash setup.sh",
    ],
)
def test_mentions_of_gh_pr_publish_in_data_proceed(tmp_path, command):
    _assert_allowed(_event("bash", command, tmp_path))


# Every form below runs (or may run) a publish the gate cannot inspect.
@pytest.mark.parametrize(
    "tool,command,needle",
    [
        ("bash", "if gh pr create --title t --body bad; then echo ok; fi", "## Summary"),
        ("bash", "if ! gh pr create --body bad; then echo fail; fi", "## Summary"),
        ("bash", "GH_TOKEN=abc gh pr create --title t --body bad", "## Summary"),
        ("bash", "timeout 120 gh pr create --title t --body bad", "## Summary"),
        ("bash", "{ gh pr create --body bad; }", "## Summary"),
        ("bash", "for i in 1; do gh pr edit $i --body bad; done", "## Summary"),
        ("bash", "echo `gh pr create --body bad`", "cannot parse"),
        ("bash", "echo \"$(gh pr create --body bad)\"", "cannot parse"),
        ("bash", "x=$(gh pr create --body bad)", "## Summary"),
        ("bash", "cmd /c \"gh pr create --title t --body bad\"", "cannot parse"),
        ("powershell", "cmd /c 'gh pr create --body bad'", "cannot parse"),
        ("powershell", "iex \"gh pr create --body bad\"", "cannot parse"),
        ("powershell", "Invoke-Expression 'gh -R o/r pr create --body bad'", "cannot parse"),
        ("bash", "bash <<'EOF'\ngh pr create --title t --body bad\nEOF", "## Summary"),
        ("bash", "cat <<'EOF' | bash\ngh pr create --title t --body bad\nEOF", "## Summary"),
        ("bash", "cat <<'EOF' |\nbash\ngh pr create --body bad\nEOF", "## Summary"),
        ("bash", "eval 'gh -R o/r pr create --body bad'", "cannot parse"),
        ("bash", "eval 'gh pr create --body bad'", "cannot parse"),
        ("bash", "bash -c true; eval 'gh pr create --body bad'", "cannot parse"),
        ("bash", "eval 'gh pr create --body bad'; sh -c true", "cannot parse"),
        ("bash", "gh pr view 1; eval \"gh pr edit 1 --body bad\"", "cannot parse"),
        ("bash", "ssh host 'gh pr create --body bad'", "cannot parse"),
        ("bash", "echo 'gh pr create --body bad' | bash", "cannot parse"),
        ("bash", "printf 'gh pr create --body bad' |& sh -s", "cannot parse"),
        ("bash", "grep -h 'gh pr create' cmds.txt | xargs -0 sh -c", "cannot parse"),
        ("powershell", "echo 'gh pr create --body bad' | iex", "cannot parse"),
        ("bash", "$(echo 'gh pr create --body bad')", "cannot parse"),
        ("bash", "bash <(echo 'gh pr create --body bad')", "cannot parse"),
        ("bash", "source <(printf 'gh pr edit 1 --body bad')", "cannot parse"),
        ("bash", "python3 -c \"import os; os.system('gh pr create --body bad')\"", "cannot parse"),
        ("bash", "sh -c 'echo ok' \"$(gh pr create --body bad)\"", "cannot parse"),
        ("bash", _nest("gh -R o/r pr create --body bad", 4), "cannot parse"),
        ("bash", "git commit -m 'gh pr create", "cannot parse"),
        ("bash", "echo x 'gh pr edit 1 --body bad", "cannot parse"),
        ("bash", "cat <<EOF\ngh pr create --body bad", "## Summary"),
        ("bash", "cat <<EOF > x\n$(gh pr create --body bad)\nEOF", "## Summary"),
        ("bash", "cat <<EOF > x\n`gh pr create --body bad`\nEOF", "cannot parse"),
        ("bash", "cat '<<' EOF\ngh pr create --body bad\nEOF", "## Summary"),
        ("bash", "cat \"<<\" EOF\ngh pr create --body bad\nEOF", "## Summary"),
        ("bash", "cat \\<< EOF\ngh pr create --body bad\nEOF", "## Summary"),
        ("bash", "cat <<<EOF\ngh pr create --body bad\nEOF", "## Summary"),
    ],
)
def test_unparsed_or_hidden_publish_forms_stay_denied(tmp_path, tool, command, needle):
    assert needle in _deny_reason(_event(tool, command, tmp_path))


def test_unparsed_reason_names_real_workarounds(tmp_path):
    reason = _deny_reason(_event("bash", "eval 'gh pr create --body bad'", tmp_path))
    assert "git commit -F" in reason and "own plain command" in reason


@pytest.mark.parametrize(
    "command",
    [
        "cat <<EOF > notes.txt\nit's\nEOF\ngh pr create -F bad.md",
        "cat <<'EOF' > notes.txt\nit's\nEOF\ngh pr create -F bad.md\necho '",
        "gh pr create -F ok.md; cat <<EOF\nit's\nEOF\ngh pr edit 1 -F bad.md",
        "cat <<-EOF >n.txt\n\tit's\n\tEOF\ngh pr edit 1 -F bad.md",
        "echo $'it\\'s'; gh pr create -F bad.md",
        "cat > /tmp/b.md <<'EOF'\nit's a body\nEOF\ngh -R o/r pr edit 3 --body-file bad.md",
    ],
)
def test_heredoc_and_ansi_c_quotes_do_not_hide_a_later_command(tmp_path, command):
    """Q2 / G7: an apostrophe in a heredoc or `$'...'` must not swallow later text."""
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "bad.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))


def _ship_recipe() -> str:
    text = (REPO / ".claude" / "skills" / "ship" / "references" / "pr-creation.md").read_text(
        encoding="utf-8"
    )
    start = text.index("gh pr create --draft")
    recipe = text[start : text.index("\n```", start)]
    # Q2 shape 1: `--body "$(cat <<'EOF' ... EOF\n)"` is read as the literal body.
    assert "$(cat <<'EOF'\n## Summary\n" in recipe and recipe.endswith("EOF\n)\"")
    return recipe


def test_ship_recipe_with_quotes_table_apostrophe_and_backticks_proceeds(tmp_path):
    recipe = _ship_recipe()
    extra = (
        'Implementation of the "fast path" feature; it\'s `pytest -k "a or b"` (ok).\n\n'
        '| a | b |\n|---|---|\n| "x y" | (z) & `w` |'
    )
    command = recipe.replace("Implementation of <feature name>.", extra, 1)
    assert command != recipe
    _assert_allowed(_event("bash", command, tmp_path))
    _assert_allowed(_event("bash", recipe, tmp_path))


def test_ship_recipe_without_headings_is_denied(tmp_path):
    recipe = _ship_recipe()
    command = recipe.replace("## Summary\n", "", 1).replace("## Test plan\n", "", 1)
    reason = _deny_reason(_event("bash", command, tmp_path))
    assert "## Summary" in reason and "## Test plan" in reason
    # A complete recipe body must not hide a later command.
    hidden = recipe.replace("Implementation", "It's \"quoted\"", 1) + "\ngh pr edit 3 --body bad"
    assert "## Summary" in _deny_reason(_event("bash", hidden, tmp_path))


@pytest.mark.parametrize(
    "body,verdict",
    [
        ("$(cat <<-EOF\n\t## Summary\n\tx\n\t## Test plan\n\ty\n\tEOF\n)", "allow"),
        ("$(cat <<\"EOF\"\n## Summary\nsay \"hi\"\n## Test plan\ny\nEOF\n  )", "allow"),
        ("$(cat <<EOF\n\t## Summary\n\t## Test plan\nEOF\n)", "## Summary"),
        ("$(cat <<EOF\nx\\\n## Summary\n## Test plan\nEOF\n)", "## Summary"),
        ("$(cat <<'EOF'\n## Summary\n## Test plan\nEOF2\n)", "command substitution"),
        ("$(printf '## Summary\n## Test plan\n')", "command substitution"),
        ("`printf '## Summary\n## Test plan\n'`", "command substitution"),
    ],
)
def test_heredoc_substitution_shape_is_exact(tmp_path, body, verdict):
    command = f'gh pr create --title t --body "{body}"'
    if verdict == "allow":
        _assert_allowed(_event("bash", command, tmp_path))
    else:
        assert verdict in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command,needle",
    [
        (f"gh pr create --title t --body {GOOD_Q} -db bad", "## Summary, ## Test plan"),
        (f"gh pr create --title t --body {GOOD_Q} -dbbad", "## Summary, ## Test plan"),
        (f"gh pr create --title t --body {GOOD_Q} -db=bad", "## Summary, ## Test plan"),
        (f"gh pr create --title t --body {GOOD_Q} -wb bad", "## Summary, ## Test plan"),
        (f"gh pr create --title t --body {GOOD_Q} -dF bad.md", "missing required section(s): ## Test plan."),
        ("gh pr edit 3 --remove-milestone --body bad", "## Summary, ## Test plan"),
        ("gh pr create --title --help --body bad", "## Summary, ## Test plan"),
        (f"gh pr edit 3 --body {GOOD_Q} --body", "body flag --body has no value"),
        (f"gh pr create --body {GOOD_Q} -b", "body flag -b has no value"),
    ],
)
def test_combined_shorthands_and_boolean_flags_are_parsed_like_pflag(tmp_path, command, needle):
    """Q3 / Q4 / G9: the body gh really uses is the one the gate checks."""
    (tmp_path / "bad.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    assert needle in _deny_reason(_event("bash", command, tmp_path))


def test_trailing_powershell_expression_body_is_denied(tmp_path):
    """G9: `--body (expr)` ends the scanned command at `(`; the flag has no value."""
    command = f"gh pr create --body {GOOD_Q} --body (Get-Content bad.md -Raw)"
    assert "no value" in _deny_reason(_event("powershell", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "gh pr edit 3 --title \"-Fix bug\"",
        "gh pr edit 3 --add-label -bug",
        "gh pr edit 3 -t -bump",
        f"gh pr create --title '-bump deps' --body {GOOD_Q}",
        f"gh pr create --body {GOOD_Q} --title '-bump deps'",
        f"gh pr create --title t --body {GOOD_Q} --label -Flaky",
        f"gh pr create -t t -dfb {GOOD_Q}",
        f"gh pr create -B -bmain -H -Fx --body {GOOD_Q}",
        f"gh pr create --recover -bx --body {GOOD_Q}",
        f"gh pr create -T -Ftpl --body {GOOD_Q} -a -bob -r -bee -l -b -m -b -p -b",
        f"gh -R -bo/r pr create --body {GOOD_Q}",
        f"gh pr edit 3 --add-reviewer -b --remove-label -F --body {GOOD_Q}",
        f"gh pr create --title=-Fx --body {GOOD_Q}",
        f"gh pr create --body={GOOD_Q} --title x",
        f"gh pr create -b={GOOD_Q}",
        f"gh pr create --body {GOOD_Q} -d=b",
        "gh pr edit 3 --title x -- --body bad",
        f"gh pr create --body '$HOME is literal here\n{COMPLETE_BODY}'",
    ],
)
def test_values_of_value_flags_are_not_body_flags(tmp_path, command):
    """Q4: a value that starts with `-b` / `-F` belongs to its flag."""
    _assert_allowed(_event("bash", command, tmp_path))


def test_unknown_long_flag_does_not_swallow_a_body_flag(tmp_path):
    """Q4: unknown flags are not given a value, so `--body` after one still counts."""
    command = f"gh pr create --body {GOOD_Q} --frobnicate --body bad"
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


def test_subshell_cd_is_undone_at_the_closing_paren(tmp_path):
    """G4: `(cd X)` does not move the parent shell; `(cd X && gh ...)` does."""
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "pr.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("bash", "(cd sub) && gh pr create -F pr.md", tmp_path))
    assert "## Test plan" in _deny_reason(
        _event("bash", "(cd sub && gh pr create -F pr.md)", tmp_path)
    )


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", "if true; then cd sub; fi; gh pr create -F pr.md"),
        ("bash", "{ cd sub; }; gh pr create -F pr.md"),
        ("bash", "builtin cd sub; gh pr create -F pr.md"),
        ("bash", "command cd sub && gh pr create -F pr.md"),
        ("bash", "time cd sub; gh pr create -F pr.md"),
        ("powershell", "if ($true) { Set-Location sub }; gh pr create -F pr.md"),
    ],
)
def test_cd_that_is_not_the_first_word_blocks_a_relative_body_file(tmp_path, tool, command):
    """G4: a `cd` inside another construct cannot be followed."""
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    assert "cannot resolve" in _deny_reason(_event(tool, command, tmp_path))


@pytest.mark.parametrize("opts", ["-P", "-L", "-e", "-@", "--", "-P --"])
def test_cd_options_are_skipped_before_the_target(tmp_path, opts):
    """G12: `cd -P DIR` moves to DIR."""
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "pr.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    command = f"cd {opts} sub && gh pr create -F pr.md"
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))


def test_ansi_c_quoted_body_is_decoded(tmp_path):
    """G7: `$'...'` decodes `\\n`, `\\t`, `\\\\`, `\\'` and `\\"`."""
    good = "$'## Summary\\nit\\'s \\\"done\\\"\\n\\n## Test plan\\n\\tran it\\n'"
    _assert_allowed(_event("bash", f"gh pr create --body {good}", tmp_path))
    bad = "$'## Summary\\n## Test plan x\\n'"
    assert "## Test plan" in _deny_reason(_event("bash", f"gh pr create --body {bad}", tmp_path))


def test_utf8_bom_body_file_proceeds(tmp_path):
    """G14: a BOM before `## Summary` must not hide the first heading."""
    (tmp_path / "bom.md").write_bytes(b"\xef\xbb\xbf" + COMPLETE_BODY.encode("utf-8"))
    _assert_allowed(_event("bash", "gh pr create -F bom.md", tmp_path))


def test_huge_shell_call_that_mentions_gh_is_denied(tmp_path):
    """Q3 cap: very long calls are not scanned segment by segment."""
    filler = "; ".join(f"true {i}" for i in range(1001))
    reason = _deny_reason(_event("bash", f"{filler}; gh pr view 1", tmp_path))
    assert "more than 1000" in reason
    _assert_allowed(_event("bash", f"{filler}; git status", tmp_path))


def test_registration_skips_the_gate_when_the_script_is_missing(tmp_path):
    """A checkout without the gate script must not deny every shell call."""
    (entry,) = _entries()
    assert entry["bash"].startswith("[ -f scripts/copilot-pr-publication-gate.py ] || exit 0;")
    assert entry["powershell"].startswith(
        "if (-not (Test-Path -LiteralPath 'scripts/copilot-pr-publication-gate.py' -PathType Leaf)) { exit 0 };"
    )
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    env = {**os.environ}
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    command = f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"
    proc = _run_hook(
        json.dumps(_event("bash", command, tmp_path)), [bash, "-c", entry["bash"]], tmp_path, env
    )
    assert proc.returncode == 0, proc
    assert proc.stdout.strip() == ""


def test_registered_powershell_command_skips_a_missing_script(tmp_path):
    (entry,) = _entries()
    path = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if pwsh is None:
        pytest.skip("PowerShell not available")
    command = f"gh pr create --body {shlex.quote(INCOMPLETE_BODY)}"
    proc = _run_hook(
        json.dumps(_event("powershell", command, tmp_path)),
        [pwsh, "-NoProfile", "-Command", entry["powershell"]],
        tmp_path,
        {**os.environ, "PATH": path},
    )
    assert proc.returncode == 0, proc
    assert proc.stdout.strip() == ""


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --body '## Summary\nx\n''## Test plan\ny'",
        'gh pr create --body "## Summary\nx\n""## Test plan\ny"',
    ],
)
def test_powershell_doubled_quote_is_a_literal_quote(tmp_path, command):
    """`''` / `""` inside PowerShell quotes is one quote character."""
    assert "## Test plan" in _deny_reason(_event("powershell", command, tmp_path))


def test_powershell_crlf_here_string_proceeds(tmp_path):
    command = "gh pr create --body @'\r\n## Summary\r\nx\r\n## Test plan\r\n'@"
    _assert_allowed(_event("powershell", command, tmp_path))


def test_powershell_unquoted_escape_letters_are_kept_for_the_hint(tmp_path):
    reason = _deny_reason(_event("powershell", "gh pr create --body x`ny", tmp_path))
    assert "here-string" in reason
    bash_reason = _deny_reason(_event("bash", "gh pr create --body 'x`ny'", tmp_path))
    assert "here-string" not in bash_reason


@pytest.mark.skipif(os.name == "nt", reason="a POSIX file name with a backslash")
def test_bash_double_quote_backslash_escape_is_decoded(tmp_path):
    (tmp_path / "a\\b.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("bash", 'gh pr create --body-file "a\\\\b.md"', tmp_path))


def test_windows_absolute_body_file_is_not_joined_to_cwd(tmp_path):
    reason = _deny_reason(_event("powershell", "gh pr create -F C:\\x\\pr.md", tmp_path))
    assert "(resolved to C:\\x\\pr.md)" in reason


# -- PR #1306 round 3 review fixes (R1-R11) -------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "bash <<B; cat <<A\ngh pr create --body bad\nB\njunk\nA",
        "bash <<B && cat <<A\ngh pr create --body bad\nB\njunk\nA",
        "sh -s <<'B'; cat <<'A'\ngh pr create --body bad\nB\njunk\nA",
        "cat <<A | cat <<B\ngh pr create --body bad\nA\nx\nB",
        "cat <<A > >(bash)\ngh pr create --body bad\nA",
    ],
)
def test_heredoc_lines_are_skipped_only_when_every_pending_heredoc_is_data(tmp_path, command):
    """R1: bash reads every pending heredoc on a line in order."""
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


def test_two_data_heredocs_on_one_line_are_both_skipped(tmp_path):
    command = "cat <<'A' >a.txt; tee b.txt <<B >/dev/null\nit's gh pr create\nA\nrun gh pr edit\nB"
    _assert_allowed(_event("bash", command, tmp_path))


def _cwd_tree(tmp_path: Path) -> None:
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "pr.md").write_text(INCOMPLETE_BODY, encoding="utf-8")


@pytest.mark.parametrize(
    "command",
    [
        "(Set-Location sub); gh pr create --body-file pr.md",
        "(cd sub); gh pr create --body-file pr.md",
        "$(Set-Location sub); gh pr create --body-file pr.md",
    ],
)
def test_powershell_parentheses_do_not_scope_the_location(tmp_path, command):
    """R2: `(...)` / `$(...)` share the caller's location in PowerShell."""
    _cwd_tree(tmp_path)
    assert "## Test plan" in _deny_reason(_event("powershell", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "( cd sub; case x in x) gh pr create -F pr.md;; esac )",
        "( cd sub; case x in (x) gh pr create -F pr.md;; esac )",
        "cd sub; ( case x in x) :;; esac ); gh pr create -F pr.md",
        ") cd sub; gh pr create -F pr.md",
        "(cd sub) ) ; gh pr create -F pr.md",
    ],
)
def test_case_pattern_or_unmatched_paren_loses_the_cwd(tmp_path, command):
    """R3: a `)` that does not close a subshell must not restore a cwd."""
    _cwd_tree(tmp_path)
    assert "cannot resolve" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", "echo 'gh pr create --body bad' | sudo bash"),
        ("bash", "echo 'gh pr create --body bad' | env bash"),
        ("bash", "echo 'gh pr create --body bad' | /bin/bash"),
        ("bash", "echo 'gh pr create --body bad' | tee x | timeout 5 sh"),
        ("bash", "echo 'gh pr create --body bad' | { bash; }"),
        ("bash", "echo 'gh pr create --body bad' | (bash)"),
        ("bash", "echo 'gh pr create --body bad' | while read l; do eval \"$l\"; done"),
        ("bash", "echo 'gh pr create --body bad' | parallel"),
        ("bash", "echo 'gh pr create --body bad' | ssh localhost"),
        ("bash", "echo 'gh pr create --body bad' | grep gh | bash"),
        ("bash", "echo 'gh pr create --body bad' | sort --compress-program=sh"),
        ("bash", "echo 'gh pr create --body bad' | rg --pre sh x"),
        ("bash", "echo 'gh pr create --body bad' | LESSOPEN='|sh %s' less"),
        ("bash", "echo 'gh pr create --body bad' | grep \"$(bash)\""),
        ("bash", "echo 'gh pr create --body bad' > >(bash)"),
        ("bash", "echo 'gh pr create --body bad' &> >(bash)"),
        ("bash", "printf 'gh pr create --body bad\\n' 2> >(sh)"),
        ("bash", "echo 'gh pr create --body bad' >&2 2> >(bash)"),
        ("powershell", "echo 'gh pr create --body bad' | % { iex $_ }"),
        ("powershell", "echo 'gh pr create --body bad' | ForEach-Object { Invoke-Expression $_ }"),
        ("powershell", "echo 'gh pr create --body bad' | Invoke-Expression"),
    ],
)
def test_data_flowing_into_another_command_is_not_exempt(tmp_path, tool, command):
    """R4: only pure filter stages may follow a data command that mentions gh."""
    assert "cannot parse" in _deny_reason(_event(tool, command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "echo 'gh pr create' | grep gh",
        "grep -rn 'gh pr create' docs | sort | uniq -c | head -n 5",
        "git log --oneline --grep 'gh pr edit' | wc -l",
        "rg 'gh pr new' docs | tail -3 | cat",
        "ls 'pr create' gh x",
    ],
)
def test_data_piped_into_pure_filters_proceeds(tmp_path, command):
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "GIT_EDITOR='gh pr create --body bad #' git commit",
        "GIT_EXTERNAL_DIFF='gh pr create --body bad #' git show --ext-diff",
        "X='gh pr edit 1 --body bad' echo hi",
    ],
)
def test_env_assignment_values_are_scanned(tmp_path, command):
    """R5: `VAR=...` before a data command can carry code."""
    assert "cannot parse" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "echo {gh pr create --body bad}.Invoke()",
        "echo 'x' {gh pr create --body bad}.Invoke()",
        "Write-Output 'gh pr create --body bad'.Invoke",
        "echo $('gh pr create --body bad')",
    ],
)
def test_powershell_scriptblocks_in_data_commands_are_not_exempt(tmp_path, command):
    """R6: `{...}.Invoke()` runs inside an `echo` argument."""
    assert "cannot parse" in _deny_reason(_event("powershell", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "awk 'BEGIN{system(\"gh pr create --body bad\")}'",
        "awk 'BEGIN{print \"x\" | \"gh pr create --body bad\"}'",
        "awk 'BEGIN{\"gh pr create --body bad\" | getline l}'",
        "awk 'BEGIN{print \"gh pr create --body bad\" > \"/dev/stderr\"}'",
        "sed -n '1e gh pr create --body bad' x",
        "sed '/gh pr create/p' x",
        "sed -n 's/x/gh pr create --body bad/e' x",
        "sed -n 's/gh pr create/x/w out.sh' x",
        "sed -n '/gh pr create/p;1e date' x",
        "sed -n -e '/gh pr create/p' -e '1e x' x",
        "git grep -O'gh pr create --body bad;' x",
        "git grep --open-files-in-pager='gh pr create --body bad;' x",
        "git log --ext-diff --grep 'gh pr create'",
        "git show --textconv 'gh pr edit'",
        "git -c core.pager='gh pr create --body bad' log",
        "git -c core.editor='gh pr create --body bad #' commit",
        "rg --pre 'gh pr create' x",
        "rg --pre=x 'gh pr create' x",
    ],
)
def test_data_commands_that_can_run_code_are_not_exempt(tmp_path, command):
    """R8: awk system/getline/pipes, sed e/w, git pagers and diff drivers, rg --pre."""
    assert "cannot parse" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "awk '/gh pr create/' notes.md",
        "sed -n '/gh pr create/p' notes.md",
        "sed -n 's/gh pr create/gh pr new/gp' notes.md",
    ],
)
def test_plain_awk_and_sed_reads_proceed(tmp_path, command):
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "true && cd sub || cd ..; gh pr create -F pr.md",
        "false || cd sub; gh pr create -F pr.md",
        "cd sub | true; gh pr create -F pr.md",
        "cd sub & gh pr create -F pr.md",
    ],
)
def test_conditional_or_background_cd_loses_the_cwd(tmp_path, command):
    """R8: a `cd` joined by `||`, `|` or `&` may or may not move the shell."""
    _cwd_tree(tmp_path)
    assert "cannot resolve" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "ls '" + "gh " * 70000 + "'",
        "ls '" + "gh -x " * 35000 + "'",
        "echo '" + "gh pr " * 35000 + "'",
        "ls '" + "gh pr x" * 30000 + "pr create'",
    ],
    ids=["gh-x70000", "gh-flag-x35000", "gh-pr-x35000", "gh-pr-x-x30000"],
)
def test_adversarial_long_input_finishes_quickly(tmp_path, command):
    """R9: the hook times out open at 15 s, so matching must stay linear."""
    import time

    assert len(command) > 190_000
    start = time.monotonic()
    proc = _run_hook(json.dumps(_event("bash", command, tmp_path)))
    assert time.monotonic() - start < 3, proc
    assert proc.returncode in (0, 2)


@pytest.mark.parametrize(
    "body,needle",
    [
        ("$'## Summary\\n## Test plan\\nCloses \\x235\\n'", "## Closure evidence"),
        ("$'## Summary\\n## Test plan\\nCloses \\0435\\n'", "## Closure evidence"),
        ("$'## Summary\\n## Test plan\\nCloses \\u00235\\n'", "## Closure evidence"),
        ("$'## Summary\\n## Test plan\\cJCloses #5\\n'", "## Closure evidence"),
        ("$'## Summary\\n## Test plan\\rx'", "## Test plan"),
    ],
)
def test_ansi_c_escapes_are_decoded_like_bash(tmp_path, body, needle):
    """R10: `\\xHH`, `\\NNN`, `\\uHHHH`, `\\cX`, ... cannot hide text from the gate."""
    assert needle in _deny_reason(_event("bash", f"gh pr create --body {body}", tmp_path))


def test_ansi_c_escaped_headings_are_decoded(tmp_path):
    body = "$'\\x23\\043 Summary\\nx\\n\\u0023\\U00000023 Test plan\\ny\\a\\e\\v\\f\\b\\E\\n'"
    _assert_allowed(_event("bash", f"gh pr create --body {body}", tmp_path))


@pytest.mark.parametrize(
    "tool,command,needle",
    [
        ("powershell", "<# note #> gh pr create --body bad", "## Summary"),
        ("powershell", "<# gh pr create --body bad #> ls", "## Summary"),
        ("powershell", "ls # x #> gh pr create --body bad", "## Summary"),
        ("bash", "gh alias set --shell zz 'gh pr create --body bad' && gh zz", "cannot parse"),
    ],
)
def test_block_comments_and_gh_aliases_do_not_hide_a_publish(tmp_path, tool, command, needle):
    assert needle in _deny_reason(_event(tool, command, tmp_path))


# -- PR #1306 round 4 critic fixes (I1-I12) --------------------------------------

BAD_PR = "gh pr create --title t --body bad"


@pytest.mark.parametrize(
    "command",
    [
        f"$(cat <<'EOF'\n{BAD_PR}\nEOF\n)",
        f"eval $(cat <<'EOF'\n{BAD_PR}\nEOF\n)",
        f"bash <(cat <<'EOF'\n{BAD_PR}\nEOF\n)",
        f"source <(cat <<'EOF'\n{BAD_PR}\nEOF\n)",
        f"( cat <<'EOF'\n{BAD_PR}\nEOF\n) | bash",
        f"{{\ncat <<'EOF'\n{BAD_PR}\nEOF\n}} | bash",
        f"if true; then\ncat <<'EOF'\n{BAD_PR}\nEOF\nfi | bash",
        f"exec 3> >(bash); cat <<'EOF' >&3\n{BAD_PR}\nEOF",
        f"x=$(cat <<'EOF'\n{BAD_PR}\nEOF\n); $x",
        f"for i in 1; do\ncat <<'EOF'\n{BAD_PR}\nEOF\ndone | bash",
        f"until false; do\ncat <<'EOF'\n{BAD_PR}\nEOF\nbreak; done | bash",
        f"`cat <<'EOF'\n{BAD_PR}\nEOF\n`",
        f"function f {{\ncat <<'EOF'\n{BAD_PR}\nEOF\n}}\nf | bash",
    ],
    ids=["H1", "H2", "H3", "H4", "H5", "H6", "H7", "H9", "H21", "for", "until", "backtick", "function"],
)
def test_heredoc_sink_inside_a_group_or_substitution_is_scanned(tmp_path, command):
    """I1: a cat/tee heredoc is data only at depth 0, outside any group or `exec N>`."""
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        f"echo $'\\c'; {BAD_PR} # '",
        f"echo $'\\c'\n{BAD_PR}\n: '",
    ],
    ids=["A1", "A2"],
)
def test_ansi_c_control_escape_never_eats_the_closing_quote(tmp_path, command):
    """I2: bash finds the closing `'` first (a backslash skips one character)."""
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", f"echo ${{x:- #}}; {BAD_PR}"),
        ("bash", f"echo `: #`; {BAD_PR}"),
        ("bash", f"echo ${{x// #/}}; {BAD_PR}"),
        ("powershell", f"echo ${{a #}}; {BAD_PR}"),
    ],
    ids=["K1", "K2", "K8", "P10"],
)
def test_hash_inside_a_parameter_or_backtick_span_is_not_a_comment(tmp_path, tool, command):
    """I3: `#` inside an open `${...}` or backtick span does not start a comment."""
    assert "## Summary" in _deny_reason(_event(tool, command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "cd -e sub; gh pr create -F pr.md",
        "cd -P sub; gh pr create -F pr.md",
        "cd -@ sub; gh pr create -F pr.md",
        "Set-Location -x sub; gh pr create -F pr.md",
        "sl -- sub; gh pr create -F pr.md",
        "Set-Location -Path -x; gh pr create -F pr.md",
    ],
    ids=["P13", "P14", "P16", "unknown-param", "double-dash", "path-dash"],
)
def test_powershell_cd_option_words_lose_the_location(tmp_path, command):
    """I4: `cd -P/-L/-e/-@/--` is bash; in PowerShell a `-` argument is unresolved."""
    _cwd_tree(tmp_path)
    assert "cannot resolve" in _deny_reason(_event("powershell", command, tmp_path))


def test_powershell_set_location_path_is_followed(tmp_path):
    (tmp_path / "pr.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    command = "Set-Location -Path sub; gh pr create -F pr.md"
    _assert_allowed(_event("powershell", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        f"echo '{BAD_PR}' | less",
        f"echo '{BAD_PR}' | sort --compress-prog=bash -S 4k",
        f"echo '{BAD_PR}' | sort --co=sh",
        f"export LESSOPEN='|-bash %s'; echo '{BAD_PR}' | grep gh",
        f"LESSCLOSE='bash %s' git log --grep '{BAD_PR}'",
        f"exec 3> >(bash); echo '{BAD_PR}' >&3",
        f"exec > >(bash); printf '%s' '{BAD_PR}'",
        f"GIT_PAGER=sh git log --grep '{BAD_PR}'",
        f"export GIT_EDITOR=sh; git commit -e -m '{BAD_PR}'",
        f"printf -v x '%s' '{BAD_PR}'; eval \"$x\"",
        f"git grep -nO'{BAD_PR};' x",
        f"gh codespace ssh -c x -- '{BAD_PR}'",
        f"gh cs ssh -- '{BAD_PR}'",
        f"gh extension exec x '{BAD_PR}'",
        f"gh ext exec x '{BAD_PR}'",
    ],
    ids=[
        "F1-less", "X1-compress-prog", "X2-co", "F2-lessopen", "lessclose", "D44-exec-fd",
        "exec-stdout", "git-pager", "git-editor", "printf-v", "D30-git-grep-nO",
        "D47-codespace", "cs", "D48-extension", "ext",
    ],
)
def test_data_whose_output_a_program_may_run_is_not_exempt(tmp_path, command):
    """I5 (+ tightening): pagers, editors, fd redirects, variables and remote runners."""
    assert "cannot parse" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        f"echo '{BAD_PR}' -OutVariable x; iex \"$x\"",
        f"echo {{{BAD_PR}}} -ov x; $x.Invoke()",
        f"echo '{BAD_PR}' -PipelineVariable:x",
        f"echo '{BAD_PR}' | sort {{ iex $_ }}",
        f"echo '{BAD_PR}' | sort -Property {{ iex $_ }}",
    ],
    ids=["P2-outvariable", "scriptblock-ov", "pipelinevariable", "sort-brace", "P5"],
)
def test_powershell_data_into_variables_or_scriptblocks_is_not_exempt(tmp_path, command):
    """I12: `-OutVariable x` then `iex $x`; a scriptblock argument to a filter stage."""
    assert "cannot parse" in _deny_reason(_event("powershell", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "python -m pytest backend/tests -p no:cacheprovider -q && gh pr create --title t --body-file pr.md",
        "python3 -m pytest -c pytest.ini -q; gh pr create --title t -F pr.md",
        "python3 tool.py -c x; gh pr create --title t -F pr.md",
        "node script.js -e x; gh pr create --title t -F pr.md",
        "python -- x.py -c y; gh pr create --title t -F pr.md",
        "cd sub || exit 1; cd .. ; gh pr create --title t --body-file pr.md",
        "ls sl && gh pr create --title t -F pr.md",
        "echo test case; (true); gh pr create --title t -F pr.md",
        "gh pr list --search create; gh pr create --title t -F pr.md",
        "ls *.txt; gh pr create --title t -F pr.md",
    ],
    ids=["R1", "R2", "py-script", "node-script", "py-dashdash", "R4", "R7", "R16", "pr-list", "glob"],
)
def test_round_three_false_denies_proceed(tmp_path, command):
    """I8-I10: interpreter options, `cd X || exit`, `sl` and `case` only where they apply."""
    _cwd_tree(tmp_path)
    _assert_allowed(_event("bash", command, tmp_path))


def test_cd_guarded_by_exit_is_followed(tmp_path):
    """I9: `cd X || exit 1` either moves to X or ends the shell."""
    _cwd_tree(tmp_path)
    command = "cd sub || exit 1; gh pr create --title t -F pr.md"
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "python3 -Ic 'import os'; gh pr create --title t -F pr.md",
        "python -W ignore -c 'pass'; gh pr create --title t -F pr.md",
        "node -pe 1; gh pr create --title t -F pr.md",
        "node -r x --eval=1; gh pr create --title t -F pr.md",
        "node --require x -e 1; gh pr create --title t -F pr.md",
        "env python3 -c 1 && gh pr create --title t -F pr.md",
    ],
)
def test_inline_interpreter_code_still_blocks_a_body_file(tmp_path, command):
    """I8: python `-c` and node `-e` / `-p` among the interpreter's own options."""
    _cwd_tree(tmp_path)
    assert "writes or references" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "false && cd sub; gh pr create -F pr.md",
        "[ -d sub ] && cd sub; gh pr create -F pr.md",
        "cd sub || echo no; gh pr create -F pr.md",
        "cd sub || exit 1 | true; cd sub && cd sub; gh pr create -F pr.md",
        "( cd sub; if true; then case x in x) gh pr create -F pr.md;; esac; fi )",
    ],
)
def test_cd_after_and_or_with_another_guard_loses_the_cwd(tmp_path, command):
    """I9: a cd after `&&` may not run; `cd X || CMD` continues after a failed cd."""
    _cwd_tree(tmp_path)
    assert "cannot resolve" in _deny_reason(_event("bash", command, tmp_path))


def test_sl_is_a_cd_only_in_powershell(tmp_path):
    """I10: `sl` is the PowerShell Set-Location alias, not a bash command."""
    _cwd_tree(tmp_path)
    assert "## Test plan" in _deny_reason(
        _event("powershell", "sl sub; gh pr create -F pr.md", tmp_path)
    )


@pytest.mark.parametrize(
    "command",
    [
        "eval 'gh pr -R o/r create --body bad'",
        "eval 'gh pr --repo=o/r edit 3 --body bad'",
        "eval 'gh pr -R o/r --repo o/r new'",
    ],
    ids=["M5", "M6", "two-flags"],
)
def test_flags_between_pr_and_the_subcommand_are_mentions(tmp_path, command):
    assert "cannot parse" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        'bash -c "cp bad.md g\\ood.md"; gh pr create --title t -F good.md',
        "cp bad.md g?od.md; gh pr create --title t -F good.md",
        "cp bad.md g*d.md; gh pr create --title t -F good.md",
        "bash -c 'cp bad.md g*d.md'; gh pr create --title t -F good.md",
        "cp bad.md [g]ood.md; gh pr create --title t -F good.md",
        "cp bad.md ./g[!x]od.*; gh pr create --title t -F good.md",
        "cp bad.md g?od.md*; gh pr create --title t -F good.md",
    ],
    ids=["G3-nested", "N13-question", "star", "N12-nested-star", "bracket", "negated", "trailing-star"],
)
def test_globs_and_nested_writes_to_the_body_file_are_denied(tmp_path, command):
    (tmp_path / "good.md").write_text(COMPLETE_BODY, encoding="utf-8")
    assert "writes or references" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title t --body bad -h=false",
        "gh pr create --title t --body bad -dh=false",
        "gh pr edit 3 --body bad -h=0",
        "gh pr create --title t --body bad --help=F",
    ],
)
def test_help_flag_set_to_false_does_not_skip_the_check(tmp_path, command):
    """pflag: `-h=false` sets help to false, so gh publishes."""
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize("command", ["gh pr create -h=true", "gh pr create --help=1"])
def test_help_flag_set_to_true_proceeds(tmp_path, command):
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", "cat <<E\n" * 25_000 + BAD_PR),
        ("bash", 'echo "' + "$(cat <<E\n" * 20_000 + '"\n' + BAD_PR),
        ("powershell", "# " * 100_000 + "#>; " + BAD_PR),
        ("bash", "echo " + "python " * 28_000 + "; gh pr create --title t -F good.md"),
    ],
    ids=["heredoc-unterminated-x25000", "dq-heredoc-sub-x20000", "ps-hash-x100000", "python-x28000"],
)
def test_adversarial_heredoc_comment_and_interpreter_input_finishes_quickly(tmp_path, tool, command):
    """I7: every 200 KB adversarial input finishes well inside the hook timeout."""
    import time

    (tmp_path / "good.md").write_text(COMPLETE_BODY, encoding="utf-8")
    assert len(command) > 190_000
    start = time.monotonic()
    proc = _run_hook(json.dumps(_event(tool, command, tmp_path)))
    assert time.monotonic() - start < 3, proc
    assert proc.returncode in (0, 2)


def test_body_file_named_by_basename_with_a_dir_prefix_is_denied(tmp_path):
    """G3: the earlier command names `good.md`; the body flag says `./good.md`."""
    (tmp_path / "good.md").write_text(COMPLETE_BODY, encoding="utf-8")
    command = "cp bad.md good.md; gh pr create --title t -F ./good.md"
    assert "writes or references" in _deny_reason(_event("bash", command, tmp_path))


def test_popd_with_an_argument_loses_the_cwd(tmp_path):
    _cwd_tree(tmp_path)
    command = "popd +1; gh pr create -F pr.md"
    assert "cannot resolve" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "ls ${HOME} # gh pr create --body bad",
        "python -mcompileall -q .; gh pr create --title t -F pr.md",
        "exec git log -1 --format='%s>'; cat <<'EOF' > n.md\nrun gh pr create --body x\nEOF",
    ],
    ids=["closed-param-then-comment", "python-m-attached", "exec-quoted-gt"],
)
def test_round_four_rules_stay_narrow(tmp_path, command):
    _cwd_tree(tmp_path)
    _assert_allowed(_event("bash", command, tmp_path))


def test_exec_redirect_reaches_heredocs_of_nested_shells(tmp_path):
    """I1: an outer `exec 3> >(bash)` also feeds a nested shell's heredoc to bash."""
    command = "exec 3> >(bash); bash -c \"cat <<'E' >&3\ngh pr create --body bad\nE\""
    assert "## Summary" in _deny_reason(_event("bash", command, tmp_path))


# -- round five: linear scanning, heredoc blanks, path references, path reasons

K200 = 200 * 1024


def _fit(command: str) -> str:
    """Trim a generated adversarial command to at most 200 KiB."""
    return command[: K200 - len(BAD_PR) - 1] + "\n" + BAD_PR


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", _fit("".join(f"cat <<D{i}\n" for i in range(20_000)))),
        ("bash", _fit("cat <<D0\nx `true`\n" + "".join(f"cat <<{i:x}\n" for i in range(1, 20_000)) + "D0")),
        ("bash", _fit("".join(f'echo "$(cat <<D{i}\n' for i in range(12_000)))),
        ("bash", _fit("bash " * 40_000)),
        ("bash", _fit("pwsh " * 40_000)),
        ("bash", "|".join(["grep a"] * 998) + "|cat " + "w " * 95_000 + "\n" + BAD_PR),
        ("bash", "|".join(["grep a"] * 29_000)),
        ("bash", "ls *" + "a" * 1000 + "b\ngh pr create -t t -F " + "a" * (K200 - 1100)),
        ("bash", "cp x " + ("*a" * 127 + "*b ") * 790 + "; gh pr create -t t -F " + "a" * 255),
        ("bash", "cp x " + ("*a" * 20 + "*b ") * 4700 + "; gh pr create -t t -F " + "a" * 200),
        ("bash", "cp x " + ("*" + "a" * 120 + "b ") * 1600 + "; gh pr create -t t -F " + "a" * 200),
        ("bash", _fit("bash -o " * 25_000)),
        ("bash", _fit("pwsh -ep " * 22_000)),
        ("bash", "x " + "d7/*.md " * 20_000 + "\ngh pr create -t t -F good.md"),
        ("bash", "x " + "a=" * 100_000 + "\ngh pr create -t t -F good.md"),
    ],
    ids=[
        "distinct-cat-heredocs", "distinct-heredocs-after-open-one", "distinct-dq-heredoc-subs",
        "bash-words", "pwsh-words", "grep-chain-998-big-stage", "grep-chain-29000-no-gh",
        "glob-vs-long-name", "globs-255-vs-255-name", "many-short-globs", "backtracking-globs",
        "bash-option-value-chain", "pwsh-parameter-value-chain", "globs-in-a-directory", "assignment-word",
    ],
)
def test_round_five_adversarial_input_finishes_quickly(tmp_path, tool, command):
    """F1/F2: every input of 200 KiB or less finishes far inside the 15 s timeout."""
    import time

    assert 150_000 < len(command) <= K200
    start = time.monotonic()
    proc = _run_hook(json.dumps(_event(tool, command, tmp_path)))
    assert time.monotonic() - start < 3, proc
    assert proc.returncode in (0, 2)


def test_call_over_the_command_cap_is_denied_before_it_is_scanned(tmp_path):
    """F1: the cap denies at the 1001st command, before any per-command work."""
    import time

    command = "true;" * 1001 + "bash " * 38_000 + "\n" + BAD_PR
    start = time.monotonic()
    reason = _deny_reason(_event("bash", command, tmp_path))
    assert time.monotonic() - start < 3
    assert "more than 1000" in reason


@pytest.mark.parametrize(
    "body",
    [
        "$(cat << 'EOF'\n## Summary\nx\n\n## Test plan\ny\nEOF\n)",
        "$(cat <<  EOF\n## Summary\nx\n\n## Test plan\ny\nEOF\n)",
        "$(cat <<-\t\"EOF\"\n\t## Summary\n\t## Test plan\n\tEOF\n)",
    ],
    ids=["space-quoted", "two-spaces-unquoted", "strip-tab-dq"],
)
def test_blanks_after_the_heredoc_operator_are_accepted(tmp_path, body):
    """F3: bash allows blanks between `<<` / `<<-` and the delimiter."""
    _assert_allowed(_event("bash", f'gh pr create --title t --body "{body}"', tmp_path))
    bad = body.replace("## Test plan", "## Later")
    assert "## Test plan" in _deny_reason(_event("bash", f'gh pr create --title t --body "{bad}"', tmp_path))


def test_data_heredoc_with_a_blank_after_the_operator_is_skipped(tmp_path):
    command = "cat << 'EOF' > n.md\nrun gh pr create --body x\nEOF"
    _assert_allowed(_event("bash", command, tmp_path))


def _path_tree(tmp_path: Path) -> None:
    for rel in ("good.md", "abs/good.md", "abs/pr", "x/notes.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "pr.md").write_text(COMPLETE_BODY, encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "sub").mkdir()


@pytest.mark.parametrize(
    "command",
    [
        "git add docs/release-notes.md && git commit -m x && gh pr create -t t -F {t}/x/notes.md",
        "git push -u origin fix/pr-gate && gh pr create --title t --body-file {t}/abs/pr",
        "git add docs/*.md && gh pr create --title t --body-file {t}/abs/good.md",
        "git add pr.md.orig && gh pr create -F pr.md",
        "cp bad.md abs/good.md.bak; gh pr create -F good.md",
        "cp bad.md sub/*.md; gh pr create -F good.md",
        "cd abs; cp bad.md *.md; cd ..; gh pr create -F good.md",
    ],
    ids=["substring-dir", "substring-branch", "glob-other-dir", "suffix", "longer-name", "glob-subdir", "glob-after-cd"],
)
def test_words_that_only_contain_the_basename_do_not_reference_it(tmp_path, command):
    """F4: a word names the body file by its last path component, not a substring."""
    _path_tree(tmp_path)
    _assert_allowed(_event("bash", command.format(t=tmp_path.as_posix()), tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "cp bad.md good.md; gh pr create -F good.md",
        "mv bad.md ./good.md; gh pr create -F good.md",
        "printf bad | tee good.md; gh pr create -F good.md",
        "printf bad >good.md; gh pr create -F good.md",
        "printf bad 2>good.md; gh pr create -F good.md",
        "dd if=bad.md of=good.md; gh pr create -F good.md",
        "sort --output=good.md bad.md; gh pr create -F good.md",
        "sort -ogood.md bad.md; gh pr create -F good.md",
        'eval "cp bad.md good.md"; gh pr create -F good.md',
        "cp bad.md abs/g*.md; gh pr create -F {t}/abs/good.md",
        "cd abs; cp bad.md g*.md; cd ..; gh pr create -F abs/good.md",
        "cp bad.md sub/../g*.md; gh pr create -F good.md",
        "cp bad.md $D/g*.md; gh pr create -F good.md",
        "cp bad.md a*/good.md; gh pr create -F abs/good.md",
        "cd $X; cp bad.md g*.md; gh pr create -F {t}/abs/good.md",
        "cp bad.md g*.md; gh pr create -F {t}/good.md",
        "ln -s . lnk; cp bad.md lnk/g*.md; gh pr create -F good.md",
    ],
    ids=[
        "cp", "mv", "tee", "redirect", "stderr-redirect", "name-eq", "opt-eq", "attached-short",
        "spaced-word", "glob-in-body-dir", "glob-in-body-dir-after-cd", "glob-dotdot",
        "glob-variable-dir", "glob-in-dir-part", "glob-unresolved-cwd", "glob-same-dir-absolute-body",
        "glob-in-a-directory-made-by-the-call",
    ],
)
def test_writes_and_globs_naming_the_body_file_stay_denied(tmp_path, command):
    """F4: genuine writes, and globs that may name the same file, fail closed."""
    _path_tree(tmp_path)
    reason = _deny_reason(_event("bash", command.format(t=tmp_path), tmp_path))
    assert "writes or references" in reason


@pytest.mark.skipif(os.name == "nt", reason="directory symlinks need privileges on Windows")
def test_glob_through_a_symlinked_directory_names_the_body_file(tmp_path):
    _path_tree(tmp_path)
    (tmp_path / "link").symlink_to(tmp_path / "abs", target_is_directory=True)
    command = "cp bad.md link/g*.md; gh pr create -F abs/good.md"
    assert "writes or references" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", "gh pr create --title t --body-file ~/pr.md"),
        ("bash", 'gh pr create --title t --body-file "$TMPDIR/pr.md"'),
        ("bash", "gh pr create --title t --body-file=${HOME}/pr.md"),
        ("bash", 'gh pr create --title t -F "$(pwd)/pr.md"'),
        ("bash", "gh pr create --title t -F `pwd`/pr.md"),
        ("powershell", 'gh pr create --title t --body-file "$env:TEMP\\pr.md"'),
        ("powershell", "gh pr create --title t --body-file ~/pr.md"),
    ],
    ids=["tilde", "tmpdir", "brace-var", "substitution", "backtick", "ps-env", "ps-tilde"],
)
def test_body_file_path_with_a_variable_gets_a_specific_reason(tmp_path, tool, command):
    """F5: say that the path is not expanded instead of 'does not exist'."""
    _cwd_tree(tmp_path)
    reason = _deny_reason(_event(tool, command, tmp_path))
    assert "contains a variable, `~` or a command substitution" in reason
    assert "literal absolute or relative --body-file path" in reason
    assert "does not exist" not in reason


@pytest.mark.parametrize(
    "command",
    [
        "bash -o pipefail -c 'gh pr create --title t --body bad'",
        "bash --rcfile x -c 'gh pr create --title t --body bad'",
        "pwsh -NoProfile -ExecutionPolicy Bypass -Command 'gh pr create --title t --body bad'",
        "pwsh -wd . -c 'gh pr create --title t --body bad'",
    ],
    ids=["bash-o-value", "bash-rcfile", "pwsh-executionpolicy", "pwsh-wd"],
)
def test_shell_option_values_before_the_command_flag_are_skipped(tmp_path, command):
    """F1: the `-c` search stops at the first operand, but option values are skipped."""
    assert "## Test plan" in _deny_reason(_event("bash", command, tmp_path))


def test_command_flag_after_a_script_operand_is_not_a_nested_command(tmp_path):
    """bash runs `script` with `-c ...` as its arguments: the gh text is unparsed."""
    command = "bash script.sh -c 'gh pr create --title t --body bad'"
    assert "cannot parse" in _deny_reason(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command",
    [
        "cp bad.md x*.md; gh pr create -F good.md",
        "cp bad.md goo?; gh pr create -F good.md",
        "cp bad.md g*.md.x; gh pr create -F good.md",
    ],
    ids=["first-run-differs", "no-star-shorter", "last-run-differs"],
)
def test_globs_that_cannot_match_the_basename_proceed(tmp_path, command):
    _path_tree(tmp_path)
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "tool,command",
    [
        ("bash", "cp bad.md *d*md; gh pr create -F good.md"),
        ("bash", "dd if=bad.md of=g*.md; gh pr create -F good.md"),
        ("bash", "cp bad.md {t}/abs/g*.md; gh pr create -F abs/good.md"),
        ("bash", "cp bad.md s*/g*.md; gh pr create -F good.md"),
        ("bash", "cp bad.md ~/g*.md; gh pr create -F good.md"),
        ("powershell", "Copy-Item bad.md sub\\g*.md; gh pr create -F good.md"),
        ("bash", "cp bad.md x*; gh pr create -F " + "a" * 300),
        ("bash", "gh pr edit 1 -F good.md; cp bad.md good.md; gh pr edit 1 -F good.md"),
        ("bash", "cp bad.md sub/g*.md; gh pr edit 1 -F good.md; gh pr edit 1 -F sub/good.md"),
    ],
    ids=[
        "middle-run-later", "glob-after-name-eq", "absolute-glob-dir", "glob-in-glob-dir",
        "tilde-glob-dir", "backslash-glob-dir", "basename-over-255", "check-after-earlier-check",
        "same-name-other-dir",
    ],
)
def test_glob_and_repeat_checks_fail_closed(tmp_path, tool, command):
    """F4: glob runs, uncomparable directories and repeated checks of one call."""
    _path_tree(tmp_path)
    (tmp_path / "~").mkdir()
    (tmp_path / "sub" / "good.md").write_text(COMPLETE_BODY, encoding="utf-8")
    if os.name != "nt":  # directory names a Windows file system rejects
        (tmp_path / "sub\\").mkdir()
        (tmp_path / "s*").mkdir()
    reason = _deny_reason(_event(tool, command.format(t=tmp_path), tmp_path))
    assert "writes or references" in reason


def test_exactly_one_thousand_commands_are_still_scanned(tmp_path):
    """The cap denies only past 1000 commands."""
    (tmp_path / "good.md").write_text(COMPLETE_BODY, encoding="utf-8")
    command = "true;" * 999 + "gh pr create -t t -F good.md"
    _assert_allowed(_event("bash", command, tmp_path))


def test_reused_heredoc_delimiters_are_each_skipped_to_their_own_terminator(tmp_path):
    command = "cat <<'E' > a\nx\nE\ncat <<'E' > b\ngh pr create --body bad\nE\ntrue"
    _assert_allowed(_event("bash", command, tmp_path))


@pytest.mark.parametrize(
    "command,needle",
    [
        ("bash -o -c 'gh pr create --title t --body bad'", "## Test plan"),
        ("bash -- -c 'gh pr create --title t --body bad'", "cannot parse"),
    ],
    ids=["value-starting-with-dash", "double-dash-ends-options"],
)
def test_shell_option_walk_edges(tmp_path, command, needle):
    assert needle in _deny_reason(_event("bash", command, tmp_path))
