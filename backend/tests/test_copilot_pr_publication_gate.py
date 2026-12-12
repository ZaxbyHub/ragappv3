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


def test_non_shell_tool_mentioning_gh_pr_create_proceeds(tmp_path):
    """Only the structured shell command is gated, not arbitrary tool args."""
    event = {
        "sessionId": "s",
        "timestamp": 1,
        "cwd": str(tmp_path),
        "toolName": "edit",
        "toolArgs": json.dumps(
            {"path": "notes.md", "new_str": 'run gh pr create --body "x" later'}
        ),
    }
    verdict, _, proc = _Client().run_tool(event)
    assert verdict == "allow", proc
    assert proc.returncode == 0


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
    "command",
    [
        "gh pr edit 5 --title 'fix: x' --body junk",
        "gh pr edit 5 --add-label bug --body-file -",
        "gh pr create --title 'fix: x'",
        "gh pr edit 5 --add-label bug && gh pr create --body junk",
    ],
)
def test_body_less_edit_exemption_is_narrow(tmp_path, command):
    _assert_denied_before_publisher(_Client(), _event("bash", command, tmp_path), "Blocked")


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


@pytest.mark.parametrize("command", ["gh pr edit 5 -bjunk", "gh pr create -Fbad.md"])
def test_attached_short_body_flags_are_gated(tmp_path, command):
    (tmp_path / "bad.md").write_text(INCOMPLETE_BODY, encoding="utf-8")
    _assert_denied_before_publisher(_Client(), _event("bash", command, tmp_path), "Blocked")


def test_attached_short_body_flag_with_complete_body_proceeds(tmp_path):
    (tmp_path / "ok.md").write_text(COMPLETE_BODY, encoding="utf-8")
    _assert_allowed(_event("bash", "gh pr create -Fok.md", tmp_path))
    _assert_allowed(_event("bash", f"gh pr edit 5 -b{shlex.quote(COMPLETE_BODY)}", tmp_path))


# -- PR #1306 review fixes: one regression per bypass / false deny ---------------


def _deny_reason(event: dict) -> str:
    client = _Client()
    verdict, output, proc = client.run_tool(event)
    assert verdict == "deny", proc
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
