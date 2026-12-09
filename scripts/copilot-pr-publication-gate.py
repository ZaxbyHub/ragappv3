#!/usr/bin/env python3
"""copilot-pr-publication-gate.py

Best-effort GitHub Copilot `preToolUse` guardrail, registered by
`.github/hooks/pr-publication-gate.json`. It denies `gh pr create|new|edit`
shell commands until the PR body satisfies the ragappv3 commit-pr publication
contract, nudging the agent back to the single source of truth before it
publishes.

This is a best-effort GUARDRAIL, and nothing else enforces these sections: no
CI job checks `## Summary` / `## Test plan`, and the CI `Closure evidence`
workflow (`.github/workflows/closure-evidence.yml`) checks closing PRs'
evidence in warn mode by default. Copilot CLI and Copilot cloud agent load
repository hooks from `.github/hooks/*.json` (cloud agent honors only the
`bash` command field); other agent runners do not run this hook.

The publication contract is owned by `.agents/skills/commit-pr/SKILL.md`.
This gate splits the shell command at `&&`, `||`, `;`, `|`, `&` and
newlines, and gates every `gh [global flags] pr create|new|edit` command in
it. For each one it inspects the last `--body` / `--body-file` argument (gh
keeps the last) and requires, as line-anchored headings, the sections that
contract makes mandatory:
`## Summary` and `## Test plan` always, and `## Closure evidence` when the
body closes an issue (`Closes #N` / `Fixes #N` / `Resolves #N`, detected with
the same matcher as `scripts/check_closure_evidence.py`). A `gh pr edit`
with no body flag (title, label or reviewer changes) leaves the body
unchanged and passes.

Input (stdin): the Copilot `preToolUse` event, JSON
`{sessionId, timestamp, cwd, toolName, toolArgs}`. `toolArgs` carries the
tool's arguments as a JSON-encoded string (or an object); for the `bash` and
`powershell` tools the shell command is `toolArgs.command`. Only those shell
tools are gated. If stdin is not JSON, the raw text is treated as the command.

Output: to deny, a single JSON object
`{"permissionDecision": "deny", "permissionDecisionReason": ...}` on stdout
with exit code 2 (both documented deny paths for command `preToolUse`
hooks). To allow, no output and exit 0. Any non-zero exit denies the tool
call (fail-closed), so unexpected errors on non-publishing calls allow.
"""

from __future__ import annotations

import io
import json
import re
import shlex
import sys
from pathlib import Path

# Sections commit-pr requires on every PR body.
REQUIRED_SECTIONS = ("## Summary", "## Test plan")
# Required by commit-pr when the body closes an issue.
CLOSURE_SECTION = "## Closure evidence"

SHELL_TOOLS = {"bash", "powershell"}

# Only gate commands that publish or update a PR body. `new` is a common alias
# of `create`. `gh pr ready` flips draft state and carries no body, so it is
# not gated; the body was already gated at create/edit time. Token boundaries
# avoid false positives like "enough pr edits remain".
PR_PUBLISH_RE = re.compile(
    r"(^|[^A-Za-z0-9])gh\s+pr\s+(create|new|edit)([^A-Za-z0-9]|$)",
    re.IGNORECASE,
)
# Loose form (global flags between `gh` and `pr`) for the error path only.
GH_PR_LOOSE_RE = re.compile(
    r"(^|[^A-Za-z0-9])gh\s.*?\bpr\s+(create|new|edit)([^A-Za-z0-9]|$)",
    re.IGNORECASE | re.DOTALL,
)
PR_PUBLISH_SUBCOMMANDS = {"create", "new", "edit"}
# gh global flags that take their value as the next token.
GH_VALUE_FLAGS = {"-R", "--repo"}
# Characters of the shell control operators that separate simple commands.
SEPARATOR_CHARS = set("&|;\n")

SKILL_HINT = (
    "Load .agents/skills/commit-pr/SKILL.md (the single source of truth) "
    "and satisfy its checklist before publishing."
)


def _deny(message: str) -> int:
    print(
        json.dumps(
            {
                "permissionDecision": "deny",
                "permissionDecisionReason": f"{message} {SKILL_HINT}",
            }
        )
    )
    return 2


def _command_from_event(raw: str) -> str | None:
    """Return the shell command to gate, or None when the call is not gated."""
    try:
        event = json.loads(raw)
    except ValueError:
        return raw  # Not a structured event: treat the text as the command.
    if not isinstance(event, dict):
        return None
    if event.get("toolName") not in SHELL_TOOLS:
        return None
    args = event.get("toolArgs")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if not isinstance(args, dict):
        return None
    command = args.get("command")
    return command if isinstance(command, str) else None


class _CommentStream(io.StringIO):
    """shlex skips a `#` comment with readline(); leave its newline unread so
    the newline still separates the next command."""

    def readline(self, size: int | None = -1) -> str:
        line = super().readline(size)
        if line.endswith("\n"):
            self.seek(self.tell() - 1)
            return line[:-1]
        return line


def _tokenize(command: str) -> list[str]:
    """Shell-ish tokens; control operators and newlines are separate tokens."""
    try:
        lexer = shlex.shlex(
            _CommentStream(command), posix=True, punctuation_chars="();<>|&\n"
        )
        lexer.whitespace_split = True
        # Unquoted newlines separate commands; they are not plain whitespace.
        lexer.whitespace = lexer.whitespace.replace("\n", "")
        return list(lexer)
    except ValueError:
        # Unbalanced quotes etc. -- fall back to whitespace tokens.
        return command.split()


def _segments(tokens: list[str]) -> list[list[str]]:
    """Split tokens into simple commands at `&&`, `||`, `;`, `|`, `&`, newline."""
    segments: list[list[str]] = [[]]
    for tok in tokens:
        if tok and set(tok) <= SEPARATOR_CHARS:
            segments.append([])
        else:
            segments[-1].append(tok)
    return [seg for seg in segments if seg]


def _pr_publish_args(segment: list[str]) -> tuple[str, list[str]] | None:
    """(subcommand, tokens after `gh [global flags] pr <subcommand>`), or None."""
    for i, tok in enumerate(segment):
        if tok.lower() != "gh":
            continue
        j = i + 1
        while j < len(segment) and segment[j].startswith("-"):
            # `-R o/r` / `--repo o/r` take a separate value.
            j += 2 if segment[j] in GH_VALUE_FLAGS else 1
        if (
            j + 1 < len(segment)
            and segment[j].lower() == "pr"
            and segment[j + 1].lower() in PR_PUBLISH_SUBCOMMANDS
        ):
            return segment[j + 1].lower(), segment[j + 2 :]
    return None


def _attached_short(tok: str) -> tuple[str, str] | None:
    """pflag's attached shorthand forms `-bVALUE` / `-FPATH` -> (flag, value)."""
    if len(tok) > 2 and tok[:2] in ("-b", "-F") and tok[2] != "=":
        return tok[:2], tok[2:]
    return None


def _has_body_flag(args: list[str]) -> bool:
    flags = {"--body", "-b", "--body-file", "-F"}
    return any(
        tok in flags or tok.partition("=")[0] in flags or _attached_short(tok)
        for tok in args
    )


def _extract_body(args: list[str], cwd: Path) -> str | None:
    """Return the PR body from one gh pr invocation's args, or None.

    gh keeps the last occurrence of a repeated flag, so the last body flag
    (`--body`, `-b`, `--body-file`, `-F`, their `=` forms, or the attached
    shorthand `-bVALUE` / `-FPATH`) wins.
    """
    body_flags = {"--body", "-b"}
    file_flags = {"--body-file", "-F"}

    last: tuple[str, str] | None = None
    for i, tok in enumerate(args):
        # `--body=...` / `--body-file=...` inline forms.
        if "=" in tok and tok.partition("=")[0] in body_flags | file_flags:
            key, _, val = tok.partition("=")
            last = ("file" if key in file_flags else "text", val)
        elif (attached := _attached_short(tok)) is not None:
            key, val = attached
            last = ("file" if key in file_flags else "text", val)
        elif tok in body_flags and i + 1 < len(args):
            last = ("text", args[i + 1])
        elif tok in file_flags and i + 1 < len(args):
            last = ("file", args[i + 1])
    if last is None:
        return None
    kind, value = last
    return _read_body_file(value, cwd) if kind == "file" else value


def _read_body_file(path: str, cwd: Path) -> str | None:
    if path == "-":  # body from stdin -- not inspectable here.
        return None
    try:
        return (cwd / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _closes_an_issue(body: str) -> bool:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_closure_evidence import extract_close_refs

    return bool(extract_close_refs(body))


def _has_section(body: str, heading: str) -> bool:
    return re.search(rf"^{re.escape(heading)}[ \t]*$", body, re.M) is not None


def _check_body(body: str | None) -> str | None:
    """Return a deny message for one PR body, or None when it passes."""
    if body is None:
        return (
            "Blocked: could not find a PR body (--body or --body-file) on this "
            "gh pr command. Write the exact PR body you intend to publish, "
            "including the required sections."
        )
    missing = [s for s in REQUIRED_SECTIONS if not _has_section(body, s)]
    if not _has_section(body, CLOSURE_SECTION) and _closes_an_issue(body):
        missing.append(CLOSURE_SECTION)
    if missing:
        return (
            "Blocked: PR body is missing required section(s): "
            + ", ".join(missing)
            + "."
        )
    return None


def _gate(command: str, cwd: Path) -> int:
    invocations = [
        args
        for seg in _segments(_tokenize(command))
        if (args := _pr_publish_args(seg)) is not None
    ]
    if not invocations:
        if PR_PUBLISH_RE.search(command):
            # Mentions `gh pr create|new|edit` but not as a parseable
            # invocation (e.g. inside `bash -c "..."`): no inspectable body.
            return _deny(_check_body(None))
        return 0

    for subcommand, args in invocations:
        if subcommand == "edit" and not _has_body_flag(args):
            # Title/label/reviewer edits leave the published body unchanged.
            continue
        message = _check_body(_extract_body(args, cwd))
        if message is not None:
            return _deny(message)
    return 0


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    command = _command_from_event(raw)
    if command is None:
        return 0

    cwd = Path.cwd()
    try:
        event_cwd = json.loads(raw).get("cwd")
        if isinstance(event_cwd, str) and event_cwd:
            cwd = Path(event_cwd)
    except (ValueError, AttributeError):
        pass

    try:
        return _gate(command, cwd)
    except Exception as exc:  # noqa: BLE001 -- a crash must not block all tools
        if PR_PUBLISH_RE.search(command) or GH_PR_LOOSE_RE.search(command):
            return _deny(f"Blocked: publication gate error ({exc!r}).")
        return 0


if __name__ == "__main__":
    sys.exit(main())
