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
