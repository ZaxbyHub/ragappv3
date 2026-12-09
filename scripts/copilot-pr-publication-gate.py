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
This gate splits the shell command into simple commands with a quote-aware
scanner (bash rules for the `bash` tool, PowerShell rules for the
`powershell` tool: quotes, escapes, line continuations and word-start `#`
comments are honored, and unquoted `&&`, `||`, `;`, `|`, `&`, `(`, `)` and
newlines separate commands). It gates every
`gh[.exe] [flags] pr [flags] create|new|edit` command in it, and recurses
into `bash|sh|zsh|dash -c CMD` and `pwsh|powershell -Command CMD` (up to
three levels). For each invocation it inspects the last `--body` /
`--body-file` argument (gh keeps the last) and requires, as line-anchored
headings, the sections that contract makes mandatory:
`## Summary` and `## Test plan` always, and `## Closure evidence` when the
body closes an issue (`Closes #N` / `Fixes #N` / `Resolves #N`, detected with
the same matcher as `scripts/check_closure_evidence.py`). A `gh pr edit`
with no body flag (title, label or reviewer changes) leaves the body
unchanged and passes.

Bodies the gate cannot inspect are denied with a specific reason: a body
from stdin (`--body-file -`) or a variable / command substitution, a body
file that is missing, unreadable, not a regular file or larger than 256 KiB,
a body file that an earlier command of the same shell call writes or
references (the gate reads the file before the call runs), and a relative
body file after an earlier `cd` the gate cannot resolve.

Input (stdin): the Copilot `preToolUse` event, JSON
`{sessionId, timestamp, cwd, toolName, toolArgs}`. `toolArgs` carries the
tool's arguments as a JSON-encoded string (or an object); for the `bash` and
`powershell` tools the shell command is `toolArgs.command`. Only those shell
tools are gated. If stdin is not JSON, the raw text is treated as a bash
command. A relative `--body-file` is resolved against the event `cwd`.

Output: to deny, a single JSON object
`{"permissionDecision": "deny", "permissionDecisionReason": ...}` on stdout
with exit code 2 (both documented deny paths for command `preToolUse`
hooks). To allow, no output and exit 0. Any non-zero exit denies the tool
call (fail-closed), so unexpected errors on non-publishing calls allow.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path, PureWindowsPath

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
    r"(^|[^A-Za-z0-9])gh(\.exe)?['\"]?\s+pr\s+(create|new|edit)([^A-Za-z0-9]|$)",
    re.IGNORECASE,
)
# Loose form (flags between `gh` and `pr`) for the error path only.
GH_PR_LOOSE_RE = re.compile(
    r"(^|[^A-Za-z0-9])gh(\.exe)?['\"]?\s.*?\bpr\s+(create|new|edit)([^A-Za-z0-9]|$)",
    re.IGNORECASE | re.DOTALL,
)
PR_PUBLISH_SUBCOMMANDS = {"create", "new", "edit"}
# gh flags that take their value as the next word.
GH_VALUE_FLAGS = {"-R", "--repo"}
# Unquoted characters that end a simple command.
BOUNDARY_CHARS = set(";&|\n()")
# PowerShell escape letters (`n, `t, ...) -- kept verbatim, not decoded.
PS_ESCAPE_LETTERS = set("0abefnrtuv")
# Shells whose `-c` / `-Command` argument is gated recursively.
POSIX_SHELLS = {"bash", "sh", "zsh", "dash"}
POWERSHELLS = {"pwsh", "powershell"}
MAX_NESTING = 3
# GitHub caps PR bodies around 65k characters; anything far larger is not a
# PR body, and a bounded read keeps the hook inside its fail-open timeout.
MAX_BODY_FILE_BYTES = 256 * 1024
CD_COMMANDS = {"cd", "chdir", "pushd", "set-location", "sl", "push-location"}
POP_COMMANDS = {"popd", "pop-location"}
# `$VAR`, `${VAR}`, `$env:VAR`, `$(cmd)` on one line, or a bare `$` left by
# an unquoted `$(` -- a body the gate cannot read before the call runs.
DYNAMIC_BODY_RE = re.compile(r"\$(?:\{?[\w:]+\}?|\([^\n]*\)?)?")

SKILL_HINT = (
    "Load .agents/skills/commit-pr/SKILL.md (the single source of truth) "
    "and satisfy its checklist before publishing."
)
NO_BODY = (
    "Blocked: could not find a PR body (--body or --body-file) on this "
    "gh pr command. Write the exact PR body you intend to publish, "
    "including the required sections."
)
UNPARSED = (
    "Blocked: this command mentions `gh pr create|new|edit` in a form the "
    "gate cannot parse (for example inside eval or a quoted string), so its "
    "PR body cannot be inspected. Run the gh pr command directly."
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


def _command_from_event(raw: str) -> tuple[str, str] | None:
    """Return (shell command, tool) to gate, or None when the call is not gated."""
    try:
        event = json.loads(raw)
    except ValueError:
        return raw, "bash"  # Not a structured event: treat the text as the command.
    if not isinstance(event, dict):
        return None
    tool = event.get("toolName")
    if tool not in SHELL_TOOLS:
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
    return (command, tool) if isinstance(command, str) else None


def _segments(command: str, tool: str) -> list[list[str]]:
    """Split a shell command into simple commands, each a list of words.

    Quote-aware, one character at a time: bash rules (`\\` escape, `'...'`
    literal, `"..."` with `\\` escapes) or PowerShell rules (backtick escape,
    `'...'` with `''`, `"..."` with backtick escapes and `""`, `@'...'@` /
    `@"..."@` here-strings). An unquoted escape + newline is a line
    continuation; `#` starts a comment only at the start of a word and the
    comment ends before the newline. Unquoted redirection operators become
    their own words. PowerShell escape letters (`` `n `` ...) are not decoded.
    """
    ps = tool == "powershell"
    esc = "`" if ps else "\\"
    segments: list[list[str]] = []
    words: list[str] = []
    word: list[str] = []
    started = False

    def end_word() -> None:
        nonlocal started
        if started:
            words.append("".join(word))
        word.clear()
        started = False

    def end_segment() -> None:
        end_word()
        if words:
            segments.append(list(words))
        words.clear()

    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c == esc:
            if command.startswith("\n", i + 1) or command.startswith("\r\n", i + 1):
                i += 2 if command[i + 1] == "\n" else 3
                if ps:
                    end_word()  # PowerShell continuation separates words.
                continue  # bash removes `\` + newline.
            started = True
            if i + 1 < n:
                nxt = command[i + 1]
                word.append(c + nxt if ps and nxt.lower() in PS_ESCAPE_LETTERS else nxt)
                i += 2
            else:
                word.append(c)
                i += 1
            continue
        if ps and c == "@" and i + 1 < n and command[i + 1] in "'\"":
            q = command[i + 1]
            start = i + 2
            if command.startswith("\r\n", start):
                start += 2
            elif command.startswith("\n", start):
                start += 1
            else:
                start = -1
            if start >= 0:  # here-string: ends at a line starting with q@
                end = command.find(f"\n{q}@", start - 1)
                body = command[start:] if end < 0 else command[start:end]
                word.append(body[:-1] if body.endswith("\r") else body)
                started = True
                i = n if end < 0 else end + 3
                continue
        if c == "'":
            j = i + 1
            while j < n:
                if command[j] == "'":
                    if ps and command.startswith("''", j):
                        word.append("'")
                        j += 2
                        continue
                    break
                word.append(command[j])
                j += 1
            started = True
            i = j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n:
                d = command[j]
                if d == '"':
                    if ps and command.startswith('""', j):
                        word.append('"')
                        j += 2
                        continue
                    break
                if d == esc and j + 1 < n:
                    e = command[j + 1]
                    if e == "\n":
                        j += 2
                        continue
                    if command.startswith("\r\n", j + 1):
                        j += 3
                        continue
                    if ps:
                        word.append(d + e if e.lower() in PS_ESCAPE_LETTERS else e)
                    else:
                        word.append(e if e in '$`"\\' else d + e)
                    j += 2
                    continue
                word.append(d)
                j += 1
            started = True
            i = j + 1
            continue
        if c == "#" and not started:
            while i < n and command[i] != "\n":
                i += 1
            continue
        if c in " \t\r":
            end_word()
        elif c in "<>":
            end_word()
            j = i
            while j < n and command[j] in "<>":
                j += 1
            words.append(command[i:j])
            i = j
            continue
        elif c in BOUNDARY_CHARS:
            end_segment()
        else:
            word.append(c)
            started = True
        i += 1
    end_segment()
    return segments


def _basename(word: str) -> str:
    return re.split(r"[\\/]", word)[-1]


def _is_gh(word: str) -> bool:
    return re.fullmatch(r"gh(\.exe)?", _basename(word), re.IGNORECASE) is not None


def _skip_flags(words: list[str], j: int) -> int:
    while j < len(words) and words[j].startswith("-"):
        # `-R o/r` / `--repo o/r` take a separate value.
        j += 2 if words[j] in GH_VALUE_FLAGS else 1
    return j


def _pr_publish_args(words: list[str]) -> tuple[str, list[str]] | None:
    """(subcommand, words after `gh [flags] pr [flags] <subcommand>`), or None."""
    for i, word in enumerate(words):
        if not _is_gh(word):
            continue
        j = _skip_flags(words, i + 1)
        if j < len(words) and words[j].lower() == "pr":
            k = _skip_flags(words, j + 1)
            if k < len(words) and words[k].lower() in PR_PUBLISH_SUBCOMMANDS:
                return words[k].lower(), words[k + 1 :]
    return None


def _nested_commands(words: list[str]) -> list[tuple[str, str]]:
    """(tool, CMD) for each `bash|sh|zsh|dash -c CMD` / `pwsh -Command CMD`."""
    nested = []
    for i, word in enumerate(words):
        name = _basename(word).lower()
        name = name[:-4] if name.endswith(".exe") else name
        if name not in POSIX_SHELLS | POWERSHELLS:
            continue
        ps = name in POWERSHELLS
        for j in range(i + 1, len(words) - 1):
            flag = words[j]
            if ps:
                opt = flag.lower().lstrip("-")
                is_command = flag.startswith("-") and bool(opt) and "command".startswith(opt)
            else:
                is_command = re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", flag) is not None
            if is_command:
                nested.append(("powershell" if ps else "bash", words[j + 1]))
                break
    return nested


def _apply_cd(words: list[str], cwd: Path | str) -> Path | str:
    """Follow a literal `cd DIR`; return a deny message when DIR is unresolvable."""
    first = words[0].lower()
    if first in POP_COMMANDS:
        return (
            f"Blocked: an earlier `{words[0]}` in this shell call changes the "
            "working directory in a way the gate cannot resolve, so a relative "
            "--body-file cannot be located. Pass an absolute --body-file path "
            "or run gh pr in a separate tool call."
        )
    if first not in CD_COMMANDS:
        return cwd
    args = words[1:]
    if args and args[0].lower() in ("-path", "-literalpath"):
        args = args[1:]
    target = args[0] if args else ""
    if not target or target[0] in "$~-":
        return (
            f"Blocked: an earlier `{' '.join(words[:2])}` in this shell call "
            "moves to a directory the gate cannot resolve, so a relative "
            "--body-file cannot be located. Pass an absolute --body-file path "
            "or run gh pr in a separate tool call."
        )
    return cwd if isinstance(cwd, str) else cwd / target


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


def _last_body_arg(args: list[str]) -> tuple[str, str] | None:
    """("text" | "file", value) of the last body flag, or None.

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
    return last


def _refers_to(words: list[str], path: str) -> bool:
    base = _basename(path)
    for word in words:
        for candidate in (word, word.rpartition("=")[2]):
            if candidate and (candidate == path or _basename(candidate) == base):
                return True
    return False


def _read_body_file(target: Path, shown: str) -> tuple[str | None, str | None]:
    """(body, None) or (None, deny message) for a --body-file path."""
    where = f"{shown!r} (resolved to {target})"
    try:
        if not target.exists():
            return None, f"Blocked: the PR body file {where} does not exist."
        if not target.is_file():
            return None, f"Blocked: the PR body file {where} is not a regular file."
        with target.open("rb") as fh:
            data = fh.read(MAX_BODY_FILE_BYTES + 1)
    except OSError as exc:
        return None, f"Blocked: the PR body file {where} could not be read ({exc})."
    if len(data) > MAX_BODY_FILE_BYTES:
        return None, (
            f"Blocked: the PR body file {where} is larger than "
            f"{MAX_BODY_FILE_BYTES // 1024} KiB, which is not a PR body."
        )
    return data.decode("utf-8", errors="replace"), None


def _closes_an_issue(body: str) -> bool:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_closure_evidence import extract_close_refs

    return bool(extract_close_refs(body))


def _has_section(body: str, heading: str) -> bool:
    return re.search(rf"^{re.escape(heading)}[ \t]*$", body, re.M) is not None


def _check_body(body: str, tool: str) -> str | None:
    """Return a deny message for one PR body, or None when it passes."""
    body = body.replace("\r\n", "\n")
    missing = [s for s in REQUIRED_SECTIONS if not _has_section(body, s)]
    if not _has_section(body, CLOSURE_SECTION) and _closes_an_issue(body):
        missing.append(CLOSURE_SECTION)
    if not missing:
        return None
    message = "Blocked: PR body is missing required section(s): " + ", ".join(missing) + "."
    if tool == "powershell" and re.search(r"`[nr]", body):
        message += (
            " PowerShell `n escapes are not decoded by this gate; use a "
            "here-string (@'...'@) or --body-file."
        )
    return message


def _check_invocation(
    args: list[str], cwd: Path | str, prior: list[list[str]], tool: str
) -> str | None:
    """Deny message for one `gh pr create|new|edit` invocation, or None."""
    last = _last_body_arg(args)
    if last is None:
        return NO_BODY
    kind, value = last
    if kind == "text":
        if DYNAMIC_BODY_RE.fullmatch(value):
            return (
                f"Blocked: the PR body ({value!r}) comes from a variable or "
                "command substitution, which the gate cannot inspect. Pass the "
                "body inline or via a --body-file written in an earlier tool call."
            )
        return _check_body(value, tool)
    if value == "-":
        return (
            "Blocked: the PR body comes from stdin (--body-file -), which the "
            "gate cannot inspect. Pass the body inline or via a --body-file "
            "written in an earlier tool call."
        )
    if any(_refers_to(words, value) for words in prior):
        return (
            f"Blocked: an earlier command in this shell call writes or references "
            f"the PR body file {value!r}, but the gate reads the file before the "
            "call runs. Write the body file in a separate tool call first."
        )
    target = Path(value)
    if not (target.is_absolute() or PureWindowsPath(value).is_absolute()):
        if isinstance(cwd, str):
            return cwd
        target = cwd / target
    body, error = _read_body_file(target, value)
    return error if body is None else _check_body(body, tool)


def _gate(
    command: str,
    cwd: Path | str,
    tool: str = "bash",
    depth: int = 0,
    prior: list[list[str]] | None = None,
) -> str | None:
    """Return a deny message for one shell command string, or None."""
    prior = list(prior or [])
    found = nested_parsed = False
    for words in _segments(command, tool):
        for nested_tool, nested_command in _nested_commands(words):
            if depth < MAX_NESTING:
                nested_parsed = True
                message = _gate(nested_command, cwd, nested_tool, depth + 1, prior)
                if message is not None:
                    return message
        invocation = _pr_publish_args(words)
        if invocation is None:
            prior.append(words)
        else:
            found = True
            subcommand, args = invocation
            # Title/label/reviewer edits leave the published body unchanged.
            if subcommand != "edit" or _has_body_flag(args):
                message = _check_invocation(args, cwd, prior, tool)
                if message is not None:
                    return message
        cwd = _apply_cd(words, cwd)
    if not found and not nested_parsed and PR_PUBLISH_RE.search(command):
        # Mentions `gh pr create|new|edit` but not as a parseable invocation.
        return UNPARSED
    return None


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    gated = _command_from_event(raw)
    if gated is None:
        return 0
    command, tool = gated

    cwd = Path.cwd()
    try:
        event_cwd = json.loads(raw).get("cwd")
        if isinstance(event_cwd, str) and event_cwd:
            cwd = Path(event_cwd)
    except (ValueError, AttributeError):
        pass

    try:
        message = _gate(command, cwd, tool)
    except Exception as exc:  # noqa: BLE001 -- a crash must not block all tools
        if PR_PUBLISH_RE.search(command) or GH_PR_LOOSE_RE.search(command):
            return _deny(f"Blocked: publication gate error ({exc!r}).")
        return 0
    return 0 if message is None else _deny(message)


if __name__ == "__main__":
    sys.exit(main())
