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
`bash` command field); other agent runners do not run this hook. The hook
lets every call through when no working Python 3.8+ is found or when this
script is missing from the checkout.

The publication contract is owned by `.agents/skills/commit-pr/SKILL.md`.
This gate splits the shell command into simple commands with a quote-aware
scanner (bash rules for the `bash` tool, PowerShell rules for the
`powershell` tool: quotes, bash `$'...'` strings, escapes, line
continuations, PowerShell here-strings and word-start `#` comments outside
an open `${...}` or bash backtick span are honored, and unquoted `&&`, `||`,
`;`, `|`, `&`, `(`, `)` and newlines separate commands). It gates every
`gh[.exe] [flags] pr [flags] create|new|edit` command in it, and recurses
into `bash|sh|zsh|dash [options] -c CMD` and
`pwsh|powershell [parameters] -Command CMD` (up to three levels; the command
flag counts only before the shell's first operand, `-` or `--`, and option
values such as `-o pipefail` or `-ExecutionPolicy Bypass` are skipped unless
they start with `-`). For each invocation it parses the arguments like gh
2.89.0 (pflag): flags that take a value skip it, combined shorthands such as
`-db VALUE` are split, and the last `--body` / `--body-file` (`-b` / `-F`)
wins. `--` ends the flags: a body flag
after it is a positional argument, which `gh pr create|edit` rejects, so it
is not checked. It requires,
as line-anchored headings, the sections that contract makes mandatory:
`## Summary` and `## Test plan` always, and `## Closure evidence` when the
body closes an issue (`Closes #N` / `Fixes #N` / `Resolves #N`, detected with
the same matcher as `scripts/check_closure_evidence.py`). A `gh pr edit`
with no body flag (title, label or reviewer changes) leaves the body
unchanged and passes, and so does `-h` / `--help` (not `-h=false`).

Two heredoc shapes are understood (bash only). A body written as
`--body "$(cat <<'EOF' ... EOF\n)"` (any quoting of the delimiter, blanks
allowed between `<<` / `<<-` and the delimiter, `<<-` strips leading tabs) is
read as the literal heredoc text. A `cat` or `tee` command with a real `<<` /
`<<-` operator (blanks before the delimiter allowed) writes data when it is
at paren depth 0 (not inside `( )`, `$( )`, `<( )` or `>( )`), outside any `{`
(a function body included), `if`, `while`, `until`, `for`, `select` or
`case` and any backtick span, its output is not piped or sent to a process
substitution, and the call has no bash `exec` with an output redirection
(`exec 3> >(bash)`): when every heredoc pending on a line is such data, the
heredoc lines are skipped up to their exact terminator lines, unless a
delimiter is unquoted and its lines contain `$(` or a backtick. Any other
heredoc is scanned as shell text.

Bodies the gate cannot inspect are denied with a specific reason: a body
from stdin (`--body-file -`), a body that is entirely a variable or a
command substitution (`$VAR`, `$env:VAR`, `$(...)`, or a backtick
substitution in bash; a substitution mixed with literal text is checked as
written), a body flag with no value after it (for example a PowerShell
`(expression)`), a body file path with a leading `~`, a `$` (a variable or
`$(...)`) or, in bash, a backtick (`~/pr.md`, `"$TMPDIR/pr.md"`,
`$env:TEMP\\pr.md`: the gate does not expand it, so pass a literal absolute
or relative path), a body file that is missing, unreadable, not a regular
file or larger than 256 KiB, a body file that an earlier command of the same
shell call (nested shells included) names, matches with a glob or might
write from inline code (`python -c`, `node -e` / `-p`, among the
interpreter's own options: parsing stops at python's `-m`, `--` or the
script), and a relative body file after a `cd` the gate cannot follow
(`cd $VAR`, `cd ~`, `cd -`, `popd`, a `cd` that is not the first word of its
command, such as `then cd` or `{ cd`, a `cd` after `&&`, `||`, `|` or `&`, a
`cd` before `|` or `&`, a `cd` before `||` unless `exit`, `return`, `true`
or `:` follows (`cd X || exit 1` is followed), in PowerShell a `cd` argument
starting with `-` other than `-Path` / `-LiteralPath`, or any `cd` before a
`)` that closes no subshell or sits in a `case`). Bash `cd -P` / `-L` /
`-e` / `-@` / `--` options are skipped; `sl` is a `cd` only in PowerShell.
In bash a `cd` inside `( ... )` is undone at the `)`; PowerShell parentheses
do not scope the location, so nothing is undone there.

An earlier word names the body file when its last path component, alone or
after a `name=` prefix (`of=pr.md`), is the file's basename; a redirection
target (`>pr.md`, `2>pr.md`) is a word of its own. A word with blanks or
shell syntax (`eval "cp a pr.md"`) or starting with `-` (`-opr.md`,
`--output=pr.md`) names it when it contains the basename anywhere, or holds
a glob whose last component matches it. A glob word (`*`, `?`, `[...]`, also
after a `name=` prefix) names it when its last component matches the
basename and its directory, resolved against the directory of that earlier
command, is the body file's directory (the same path, or the same existing
directory). A glob also names it when its directory does not exist yet (the
same call may create it, for example as a symlink) or cannot be compared
(it holds a glob, a `\\` or a leading `~`, or it is relative and follows a
`cd` the gate cannot follow) or when its last component or the basename is
longer than 255 characters.

A command that mentions `gh pr create|new|edit` without being a parsed
invocation is denied as unparsed (for example inside `eval`, `cmd /c`,
`iex`, a quoted string or a shell nested more than three levels deep),
except a data command. A data command is outside `( ... )`, has no `$(` or
backtick in its words, has no `VAR=x` assignment that mentions the command,
is in a call (or a shell nested in one) with no bash `exec` output
redirection and no `LESSOPEN`, `LESSCLOSE`, `PAGER`, `EDITOR`, `VISUAL` or
`EXTERNAL_DIFF` text, sends its output only to files or pure filter stages
(`grep`, `rg`, `wc`, `head`, `tail`, `sort`, `uniq`, `cat`, none with
`--pre`, `--compress-program` or an abbreviation of it, `$(`, a backtick or
braces, never `> >(...)`); output to a file another command of the same
call executes, including a FIFO, is not detected. Its first word after the
assignments is `echo` (in PowerShell with no `-OutVariable`-style variable
parameter), `printf` without `-v`, `grep`, `egrep` or `fgrep`; `rg` without
`--pre`; `awk` with no `system`, `getline`, `|` or `>`; `sed -n` with one
`/RE/p` or `s/RE/TEXT/FLAGS` script (no `e` or `w`); `git commit|log|grep|show`
with no `-c` before it and no `--ext-diff`, `--textconv` or `git grep -O`;
or a non-publishing `gh` command other than `gh alias`, `gh codespace` or
`gh extension`. Comments are not scanned, except a PowerShell line holding
`#>` (a block comment end). If the scanner ends inside an open quote or
here-string, the raw command text is matched as well. A call that mentions
`gh` is denied outright as soon as the scanner finds its 1001st command,
before any command is gated, and an unexpected error denies a call that
mentions `gh` and allows any other.

Non-goals (best-effort guardrail): `gh api` calls that create or edit pull
requests, `pwsh -EncodedCommand`, `gh` reached through `$IFS`, a variable,
an alias or a shell function, scripts run from files (including a file or
FIFO that another command of the same call executes), commands started from
`python` subprocesses, PowerShell block comments (only a `#>` on the
comment's own line is noticed) and smart quotes, and a body file replaced
between this check and the gh run (FIFO or other race).

Input (stdin): the Copilot `preToolUse` event, JSON
`{sessionId, timestamp, cwd, toolName, toolArgs}`. `toolArgs` carries the
tool's arguments as a JSON-encoded string (or an object); for the `bash` and
`powershell` tools (matched case-insensitively) the shell command is
`toolArgs.command`. Only those shell tools are gated. If stdin is not JSON,
the raw text is treated as a bash command. A relative `--body-file` is
resolved against the event `cwd`.

Output: to deny, a single JSON object
`{"permissionDecision": "deny", "permissionDecisionReason": ...}` on stdout
with exit code 2 (both documented deny paths for command `preToolUse`
hooks). To allow, no output and exit 0.
"""

from __future__ import annotations

import json
import os
import re
import sys
from bisect import bisect_left
from functools import lru_cache
from pathlib import Path, PureWindowsPath

# Sections commit-pr requires on every PR body.
REQUIRED_SECTIONS = ("## Summary", "## Test plan")
# Required by commit-pr when the body closes an issue.
CLOSURE_SECTION = "## Closure evidence"

SHELL_TOOLS = {"bash", "powershell"}

# Only gate commands that publish or update a PR body. `new` is a common alias
# of `create`. `gh pr ready` flips draft state and carries no body, so it is
# not gated; the body was already gated at create/edit time. Token boundaries
# avoid false positives like "enough pr edits remain". Anything may sit between
# `gh` and `pr` (flags, quotes), and flags between `pr` and the subcommand; see
# _mentions_publish_text.
GH_TOKEN_RE = re.compile(r"(?:^|[^A-Za-z0-9])gh(?:\.exe)?['\"]?\s", re.IGNORECASE)
TOKEN_RE = re.compile(r"\S+")
PR_TOKEN_RE = re.compile(r"(?:.*[^A-Za-z0-9_])?pr", re.IGNORECASE | re.DOTALL)
PUBLISH_TOKEN_RE = re.compile(r"(?:create|new|edit)(?![A-Za-z0-9])", re.IGNORECASE)
GH_MENTION_RE = re.compile(r"(?<![A-Za-z0-9])gh(?![A-Za-z0-9])", re.IGNORECASE)
PR_PUBLISH_SUBCOMMANDS = {"create", "new", "edit"}
# gh flags that take their value as the next word (gh 2.89.0).
GH_VALUE_FLAGS = {"-R", "--repo"}
CREATE_VALUE_FLAGS = {
    "-a", "--assignee", "-B", "--base", "-H", "--head", "-l", "--label",
    "-m", "--milestone", "-p", "--project", "--recover", "-r", "--reviewer",
    "-T", "--template", "-t", "--title",
}  # fmt: skip
EDIT_VALUE_FLAGS = {
    "--add-assignee", "--add-label", "--add-project", "--add-reviewer",
    "--remove-assignee", "--remove-label", "--remove-project",
    "--remove-reviewer", "-B", "--base", "-m", "--milestone", "-t", "--title",
}  # fmt: skip
BODY_FLAGS = {"-b": "text", "--body": "text", "-F": "file", "--body-file": "file"}
HELP = ("help", "")
# Values pflag (strconv.ParseBool) reads as true: `-h=false` turns help off.
PFLAG_TRUE = {"1", "t", "T", "true", "TRUE", "True"}
# Unquoted characters that end a simple command.
BOUNDARY_CHARS = set(";&|\n()")
# PowerShell escape letters (`n, `t, ...) -- kept verbatim, not decoded.
PS_ESCAPE_LETTERS = set("0abefnrtuv")
# Single-letter escapes decoded inside bash `$'...'` (plus \xHH, \NNN, \uHHHH,
# \UHHHHHHHH and \cX); any other escape is kept verbatim, as bash does.
ANSI_C_ESCAPES = {
    "n": "\n", "t": "\t", "\\": "\\", "'": "'", '"': '"', "?": "?", "a": "\a",
    "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "r": "\r", "v": "\v",
}  # fmt: skip
ANSI_C_NUMERIC_RE = re.compile(
    r"x([0-9A-Fa-f]{1,2})|([0-7]{1,3})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|c(.)",
    re.DOTALL,
)
# `--body "$(cat <<'EOF'` ... -- the one heredoc substitution read as a body.
HEREDOC_SUB_RE = re.compile(r"\$\(cat <<(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2\n")
HEREDOC_SUB_END_RE = re.compile(r"\n?[ \t]*\)")
HEREDOC_SINKS = {"cat", "tee"}
# First words that open / close a compound command; a heredoc inside one may
# be piped or substituted by the whole group.
BLOCK_OPENERS = {"{", "if", "while", "until", "for", "select", "case"}
BLOCK_CLOSERS = {"}", "fi", "done", "esac"}
# Shells whose `-c` / `-Command` argument is gated recursively.
POSIX_SHELLS = {"bash", "sh", "zsh", "dash"}
POWERSHELLS = {"pwsh", "powershell"}
SHELLS = POSIX_SHELLS | POWERSHELLS
# Shell options that take the next word as their value (bash `-o pipefail`,
# `-O extglob` also when combined, `-eo pipefail`; pwsh parameters by prefix).
BASH_VALUE_OPTION_RE = re.compile(r"[-+][A-Za-z]*[oO]|--rcfile|--init-file")
PS_VALUE_PARAMS = (
    "configurationfile", "configurationname", "custompipename", "encodedcommand",
    "executionpolicy", "file", "inputformat", "outputformat", "settingsfile",
    "windowstyle", "workingdirectory", "wd", "ep", "ex", "ec", "if", "inp", "of",
)  # fmt: skip
MAX_NESTING = 3
MAX_SEGMENTS = 1000
# Pipe stages that only filter text; anything else may run what it receives.
PURE_FILTERS = {"grep", "rg", "wc", "head", "tail", "sort", "uniq", "cat"}
# Variables that make a pager, editor or diff driver run a program: a call
# that names one exempts no data command.
PROGRAM_VARS_RE = re.compile(r"LESSOPEN|LESSCLOSE|PAGER|EDITOR|VISUAL|EXTERNAL_DIFF", re.IGNORECASE)
# Interpreters whose inline code may write any file (python `-c`, node `-e`,
# `-p`, `--eval`, `--print`), and their long options that take a value.
INLINE_CODE_RE = re.compile(r"(python[0-9.]*|py|node)(\.exe)?", re.IGNORECASE)
INLINE_VALUE_OPTIONS = {
    "--check-hash-based-pycs", "--require", "--import", "--loader",
    "--experimental-loader", "--conditions", "--input-type", "--title",
}  # fmt: skip
# Commands whose arguments are data: a gh mention in them is not a publish
# (rg, awk, sed and git only in the forms _is_data_command accepts).
PLAIN_DATA_COMMANDS = {"echo", "printf", "grep", "egrep", "fgrep"}
GIT_DATA_SUBCOMMANDS = {"commit", "log", "grep", "show"}
# Word fragments that let a data command run code.
AWK_CODE_MARKERS = ("system", "getline", "|", ">")
# PowerShell common parameters that store output in a variable (and aliases).
PS_VARIABLE_PARAMS = (
    "outvariable", "pipelinevariable", "errorvariable", "warningvariable",
    "informationvariable", "ov", "pv", "ev", "wv", "iv",
)  # fmt: skip
# gh commands that run code they are given (aliases, codespaces, extensions).
GH_RUNNERS = {"alias", "codespace", "cs", "extension", "extensions", "ext"}
# `sed -n SCRIPT` scripts that only print: `/RE/p` or `s/RE/TEXT/FLAGS` with
# no `e` / `w` flag and no second command.
PLAIN_SED_RE = re.compile(r"/[^/\n;]*/p|s/[^/\n;]*/[^/\n;]*/[gpIiMm0-9]*")
ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
# No file name is longer than this; a longer glob or name counts as a match.
MAX_NAME = 255
# A word with blanks or shell syntax may be code (`eval "cp a pr.md"`), and an
# option word may carry an attached value (`-opr.md`): matched as substrings.
CODE_WORD_RE = re.compile(r"[\s;&|<>()`$'\"{}]|^-")
GLOB_CHARS = "*?["
CODE_SPLIT_RE = re.compile(r"[\s;&|<>()`'\"{}=]+")
# GitHub caps PR bodies around 65k characters; anything far larger is not a
# PR body, and a bounded read keeps the hook inside its fail-open timeout.
MAX_BODY_FILE_BYTES = 256 * 1024
CD_COMMANDS = {"cd", "chdir", "pushd", "set-location", "push-location"}
POP_COMMANDS = {"popd", "pop-location"}
CD_OPTION_RE = re.compile(r"-[PLe@]+")  # bash `cd -P` / `-L` / `-e` / `-@`
# `cd X || exit`: the shell is in X afterwards or has stopped.
CD_GUARDS = {"exit", "return", "true", ":"}
# Reserved words that may precede `case` as a command word.
KEYWORD_PREFIXES = {"then", "do", "else", "{", "!"}
# `$VAR`, `${VAR}`, `$env:VAR`, `$(cmd)` on one line, a multi-line `$(...)`,
# or a bare `$` left by an unquoted `$(` -- a body the gate cannot read
# before the call runs.
DYNAMIC_BODY_RE = re.compile(r"\$(?:\{?[\w:]+\}?|\([^\n]*\)?|\(.*\))?", re.DOTALL)
BACKTICK_BODY_RE = re.compile(r"`[^`]*`")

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
    "gate cannot parse (for example inside eval, a quoted string, a pipe into "
    "a shell, a shell nested more than three levels deep or an unterminated "
    "quote), so its PR body cannot be inspected. If the text only mentions "
    "the command, write it to a file in a separate tool call and pass the "
    "file (`git commit -F FILE`, `grep -f FILE`); to publish, run the gh pr "
    "command as its own plain command."
)
TOO_LONG = (
    f"Blocked: this shell call has more than {MAX_SEGMENTS} commands and "
    "mentions gh, which the gate does not scan. Split it into smaller tool "
    "calls and run any gh pr command on its own."
)
CD_UNRESOLVED = (
    "Blocked: an earlier `{}` in this shell call moves to a directory the "
    "gate cannot resolve, so a relative --body-file cannot be located. Pass "
    "an absolute --body-file path or run gh pr in a separate tool call."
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
    tool = tool.lower() if isinstance(tool, str) else None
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


# -- scanner -------------------------------------------------------------------


def _single_quoted(command: str, i: int, ps: bool, out: list[str]) -> int | None:
    """Append `'...'` starting at i; return the index after it (None: unclosed)."""
    j = i + 1
    while j < len(command):
        if command[j] == "'":
            if ps and command.startswith("''", j):
                out.append("'")
                j += 2
                continue
            return j + 1
        out.append(command[j])
        j += 1
    return None


def _ansi_c_escape(command: str, j: int) -> tuple[str, int]:
    """Decode the bash `$'...'` escape whose backslash is at j: (text, next index)."""
    e = command[j + 1]
    if e in ANSI_C_ESCAPES:
        return ANSI_C_ESCAPES[e], j + 2
    m = ANSI_C_NUMERIC_RE.match(command, j + 1)
    if m is None:
        return "\\" + e, j + 2  # Unknown escapes stay verbatim in bash.
    hex_byte, octal, u4, u8, ctrl = m.groups()
    if ctrl is not None:
        code = ord(ctrl) & 0x1F
    else:
        code = int(octal, 8) & 0xFF if octal else int(hex_byte or u4 or u8, 16)
    return (chr(code) if code <= 0x10FFFF else "\\" + m.group(0)), m.end()


def _ansi_c_quoted(command: str, i: int, out: list[str]) -> int | None:
    """Append bash `$'...'` starting at i, decoding its escapes like bash.

    Like bash, the closing `'` is found first (a backslash skips the next
    character), and only then is the text between the quotes decoded.
    """
    j = i + 2
    while j < len(command) and command[j] != "'":
        j += 2 if command[j] == "\\" else 1
    if j >= len(command):
        return None
    text, k = command[i + 2 : j], 0
    while k < len(text):
        if text[k] == "\\" and k + 1 < len(text):
            decoded, k = _ansi_c_escape(text, k)
            out.append(decoded)
            continue
        out.append(text[k])
        k += 1
    return j + 1


def _find_from(command: str, pos: int, pattern: str, cache: dict) -> re.Match | None:
    """The first match of `pattern` (multiline) at or after pos, or None.

    Cached per pattern so repeated searches stay linear: a later pos reuses the
    last match while it is still ahead, and a pattern that failed is never
    searched again.
    """
    match = cache.get(pattern, False)
    if match is False or (match is not None and match.start() < pos):
        match = re.compile(pattern, re.MULTILINE).search(command, pos)
        cache[pattern] = match
    return match


def _terminator(
    command: str, pos: int, delim: str, strip: bool, cache: dict
) -> tuple[int, int] | None:
    """(start, end) of the first line at or after pos that is exactly `delim`
    (`<<-`: after tabs), or None.

    Every line start is indexed once per command (by its text, and by its
    text without leading tabs), so each lookup is a binary search.
    """
    index = cache.get(("lines",))
    if index is None:
        index = ({}, {})
        start = 0
        for line in command.split("\n"):
            index[0].setdefault(line, []).append(start)
            index[1].setdefault(line.lstrip("\t"), []).append(start)
            start += len(line) + 1
        cache[("lines",)] = index
    starts = index[strip].get(delim, [])
    k = bisect_left(starts, pos)
    if k == len(starts):
        return None
    end = command.find("\n", starts[k])
    return starts[k], len(command) if end < 0 else end


def _heredoc_substitution(command: str, j: int, cache: dict) -> tuple[str, int] | None:
    """(body, index after `)`) for `$(cat <<'EOF'\\nBODY\\nEOF\\n)` at j, or None."""
    m = HEREDOC_SUB_RE.match(command, j)
    if m is None:
        return None
    strip, quoted, delim = m.group(1) == "-", bool(m.group(2)), m.group(3)
    term = _terminator(command, m.end(), delim, strip, cache)
    end = None if term is None else HEREDOC_SUB_END_RE.match(command, term[1])
    if end is None:
        return None
    lines = command[m.end() : term[0]].split("\n")[:-1]
    body = "\n".join(line.lstrip("\t") if strip else line for line in lines)
    if not quoted:  # An unquoted heredoc joins `\`-continued lines.
        body = body.replace("\\\n", "")
    return body, end.end()


def _double_quoted(
    command: str, i: int, ps: bool, esc: str, out: list[str], cache: dict
) -> int | None:
    """Append `"..."` starting at i; return the index after it (None: unclosed)."""
    j, n = i + 1, len(command)
    while j < n:
        d = command[j]
        if d == '"':
            if ps and command.startswith('""', j):
                out.append('"')
                j += 2
                continue
            return j + 1
        if not ps and d == "$":
            sub = _heredoc_substitution(command, j, cache)
            if sub is not None:
                out.append(sub[0])
                j = sub[1]
                continue
        if d == esc and j + 1 < n:
            e = command[j + 1]
            if e == "\n":
                j += 2
                continue
            if command.startswith("\r\n", j + 1):
                j += 3
                continue
            if ps:
                out.append(d + e if e.lower() in PS_ESCAPE_LETTERS else e)
            else:
                out.append(e if e in '$`"\\' else d + e)
            j += 2
            continue
        out.append(d)
        j += 1
    return None


def _here_string(command: str, i: int, out: list[str]) -> tuple[int, bool] | None:
    """PowerShell `@'...'@` / `@"..."@` at i: (index after it, closed) or None."""
    q = command[i + 1]
    start = i + 2
    if command.startswith("\r\n", start):
        start += 2
    elif command.startswith("\n", start):
        start += 1
    else:
        return None
    end = command.find(f"\n{q}@", start - 1)  # ends at a line starting with q@
    body = command[start:] if end < 0 else command[start:end]
    out.append(body[:-1] if body.endswith("\r") else body)
    return (len(command), False) if end < 0 else (end + 3, True)


def _skip_heredoc_lines(
    command: str, i: int, delims: list[tuple[str, bool, bool]], cache: dict
) -> int:
    """Skip the heredoc lines after the newline at i; return the new newline index.

    Each delimiter is (word, strip_tabs, quoted). Lines are skipped only up to
    an exact terminator line; an unquoted heredoc whose lines contain `$(` or
    a backtick (which bash would run) is not skipped.
    """
    pos = i + 1
    for delim, strip, quoted in delims:
        term = _terminator(command, pos, delim, strip, cache)
        if term is None:
            return i  # No terminator: do not skip.
        sub = _find_from(command, pos, r"\$\(|`", cache)
        if not quoted and sub is not None and sub.start() < term[0]:
            return i
        pos = term[1] + 1
    return pos - 1


class _TooLong(Exception):
    """A shell call with more simple commands than the scan limit."""


def _segments(
    command: str, tool: str, sinks: bool = True, limit: int | None = None
) -> tuple[list[list[str] | str], bool, bool]:
    """Split a shell command into simple commands.

    Returns (items, ended inside a quote, saw a bash `exec` with an output
    redirection). Items are word lists, or the markers "(" / ")" for unquoted
    parentheses, "|" for a pipe (`|` or `|&`), "||", "&&" and "&"
    (background); `;` and newlines leave no marker. Quote-aware, one
    character at a time: bash rules (`\\` escape, `'...'` literal, `$'...'`
    with its escapes decoded, `"..."` with `\\` escapes and the
    `$(cat <<'EOF' ...)` body shape) or PowerShell rules (backtick escape,
    `'...'` with `''`, `"..."` with backtick escapes and `""`, `@'...'@` /
    `@"..."@` here-strings). An unquoted escape + newline is a line
    continuation; `#` starts a comment only at the start of a word outside an
    open `${...}` or bash backtick span, and the comment ends before the
    newline. Unquoted redirection operators (`<`, `>>`, `>&`, `&>`, `<<-` ...)
    become their own words. PowerShell escape letters (`` `n `` ...) are not
    decoded.

    Heredoc lines after a newline are skipped only when `sinks` is true and
    every heredoc pending on that line is a data sink: a `cat` / `tee`
    command at paren depth 0, outside any `{` (also `function f {`), `if`,
    `while`, `until`, `for`, `select` or `case` and any backtick span, whose
    output is not piped or sent to a process substitution (bash reads them
    all, in order). The scan raises _TooLong as soon as it finds more than
    `limit` simple commands.
    """
    ps = tool == "powershell"
    esc = "`" if ps else "\\"
    items: list[list[str] | str] = []
    words: list[str] = []
    word: list[str] = []
    state = {"started": False, "quoted": False, "unclosed": False, "exec": False, "count": 0}
    # Open parens, compound commands, `${` spans and bash backtick spans.
    depth = {"paren": 0, "block": 0, "brace": 0, "tick": 0}
    # Heredocs of the current command: (delimiter, strip tabs, quoted).
    heredocs: list[tuple[str, bool, bool]] = []
    # Heredocs pending on the current line, each with "is a data sink".
    pending: list[tuple[str, bool, bool, bool]] = []
    expect_delim: list[bool] = []  # [strip] while a `<<` waits for its word
    cache: dict = {}  # _find_from searches
    comment_line = [-1, -1]  # [end of line, last `#>` on it] for `#` checks

    def end_word() -> None:
        if state["started"]:
            words.append("".join(word))
            if expect_delim:
                heredocs.append((words[-1], expect_delim.pop(), state["quoted"]))
        word.clear()
        state["started"] = state["quoted"] = False

    def end_segment(sep: str) -> None:
        end_word()
        sink = (
            sinks
            and bool(words)
            and words[0] in HEREDOC_SINKS
            and sep not in ("|", "(")
            and not any(depth.values())
        )
        pending.extend(h + (sink,) for h in heredocs)
        if words:
            if words[0] in BLOCK_OPENERS or "{" in words[1:]:  # `function f {`
                depth["block"] += 1
            elif words[0] in BLOCK_CLOSERS:
                depth["block"] = max(depth["block"] - 1, 0)
            k = _first_command(words)
            if not ps and words[k : k + 1] == ["exec"] and any(
                ">" in w and not w.strip("<>&") for w in words[k + 1 :]
            ):
                state["exec"] = True  # `exec 3> >(bash)` redirects later output
            items.append(list(words))
            state["count"] += 1
            if limit is not None and state["count"] > limit:
                raise _TooLong
        words.clear()
        heredocs.clear()
        expect_delim.clear()

    def quoted(end: int | None) -> int:
        state["started"] = state["quoted"] = True
        if end is None:
            state["unclosed"] = True
            return len(command)
        return end

    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c == esc:
            if command.startswith("\n", i + 1) or command.startswith("\r\n", i + 1):
                i += 2 if command[i + 1] == "\n" else 3
                if ps:
                    end_word()  # PowerShell continuation separates words.
                continue  # bash removes `\` + newline.
            state["started"] = state["quoted"] = True
            if i + 1 < n:
                nxt = command[i + 1]
                word.append(c + nxt if ps and nxt.lower() in PS_ESCAPE_LETTERS else nxt)
                i += 2
            else:
                word.append(c)
                i += 1
            continue
        if ps and c == "@" and i + 1 < n and command[i + 1] in "'\"":
            here = _here_string(command, i, word)
            if here is not None:
                i = quoted(here[0] if here[1] else None)
                continue
        if not ps and c == "$" and command.startswith("'", i + 1):
            i = quoted(_ansi_c_quoted(command, i, word))
            continue
        if c == "'":
            i = quoted(_single_quoted(command, i, ps, word))
            continue
        if c == '"':
            i = quoted(_double_quoted(command, i, ps, esc, word, cache))
            continue
        if c == "#" and not state["started"] and not depth["brace"] and not depth["tick"]:
            if i > comment_line[0]:
                eol = command.find("\n", i)
                eol = n if eol < 0 else eol
                comment_line[:] = [eol, command.rfind("#>", i, eol) if ps else -1]
            # A PowerShell `<# ... #>` block comment ends mid-line; scan its
            # line as words instead of hiding what follows `#>`.
            if comment_line[1] < i:
                i = comment_line[0]
                continue
        if c in " \t\r":
            end_word()
        elif c in "<>" or (c == "&" and command.startswith(">", i + 1)):
            end_word()
            j = i + 1
            while j < n and command[j] in "<>":
                j += 1
            if command.startswith("&", j) and not command.startswith("&&", j):
                j += 1  # `>&2`, `<&0`
            op = command[i:j]
            if op == "<<" and not ps:
                strip = command.startswith("-", j)
                op, j = (op + "-", j + 1) if strip else (op, j)
                expect_delim[:] = [strip]
            words.append(op)
            i = j
            continue
        elif c in BOUNDARY_CHARS:
            sep = c
            if c in "|&" and command.startswith(c, i + 1):
                sep, i = c + c, i + 1  # `||`, `&&`
            elif c == "|" and command.startswith("&", i + 1):
                i += 1  # `|&` pipes stderr too.
            end_segment(sep)
            if sep == "\n" and pending:
                if all(h[3] for h in pending):
                    i = _skip_heredoc_lines(command, i, [h[:3] for h in pending], cache)
                pending.clear()
            if sep == "(":
                depth["paren"] += 1
            elif sep == ")":
                depth["paren"] = max(depth["paren"] - 1, 0)
            if sep in ("(", ")", "|", "||", "&&", "&"):
                items.append(sep)
        else:
            if c == "$" and command.startswith("{", i + 1):
                depth["brace"] += 1
            elif c == "}" and depth["brace"]:
                depth["brace"] -= 1
            elif c == "`" and not ps:
                depth["tick"] ^= 1
            word.append(c)
            state["started"] = True
        i += 1
    end_segment("")
    return items, state["unclosed"], state["exec"]


# -- invocation parsing --------------------------------------------------------


def _basename(word: str) -> str:
    return re.split(r"[\\/]", word)[-1]


def _command_name(word: str) -> str:
    name = _basename(word).lower()
    return name[:-4] if name.endswith(".exe") else name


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


def _first_command(words: list[str]) -> int:
    """Index of the first word that is not a `VAR=value` assignment."""
    k = 0
    while k < len(words) and ENV_ASSIGNMENT_RE.fullmatch(words[k]):
        k += 1
    return k


def _long_option(arg: str, names: tuple[str, ...]) -> bool:
    """True when `arg` is one of the long options `names` or a git-style prefix of one."""
    name = arg.split("=", 1)[0]
    return arg.startswith("--") and len(name) > 2 and any(n.startswith(name) for n in names)


def _git_is_data(args: list[str]) -> bool:
    """`git commit|log|grep|show` without a pager, diff driver or textconv."""
    if not args or args[0] not in GIT_DATA_SUBCOMMANDS:
        return False  # also rejects `git -c key=value ...`
    if args[0] == "grep" and any(
        _long_option(a, ("--open-files-in-pager",))
        or (a.startswith("-") and not a.startswith("--") and "O" in a)
        for a in args
    ):
        return False
    return not any(_long_option(a, ("--ext-diff", "--textconv")) for a in args)


def _ps_variable_param(word: str) -> bool:
    """`-OutVariable x`, `-ov:x`, `-PipelineVariable x`, ... (prefixes included)."""
    name = word[1:].split(":", 1)[0].lower()
    return word.startswith("-") and bool(name) and any(p.startswith(name) for p in PS_VARIABLE_PARAMS)


def _is_data_command(words: list[str], tool: str) -> bool:
    """True for echo/grep/git log/... whose gh mentions are data, not a publish."""
    if any("$(" in w or "`" in w for w in words):
        return False
    k = _first_command(words)
    if k >= len(words) or _mentions_publish(words[:k]):
        return False  # `GIT_EDITOR='gh pr create ...' git commit`
    name, args = words[k], words[k + 1 :]
    if tool == "powershell" and name == "echo":
        # `echo 'gh pr create' -OutVariable x; iex "$x"`
        return not any(_ps_variable_param(a) for a in args)
    if name == "printf":
        return not any(a.startswith("-v") for a in args)  # `printf -v x ...; eval "$x"`
    if name in PLAIN_DATA_COMMANDS:
        return True
    if name == "rg":
        return not any(a.startswith("--pre") for a in args)
    if name == "awk":
        return not any(m in a for a in args for m in AWK_CODE_MARKERS)
    if name == "sed":
        return (
            len(args) >= 2
            and args[0] == "-n"
            and PLAIN_SED_RE.fullmatch(args[1]) is not None
            and not any(a.startswith("-") for a in args[2:])
        )
    if name == "git":
        return _git_is_data(args)
    # `gh alias set` stores a command that later runs; `gh codespace ssh` and
    # `gh extension exec` run what they are given.
    return _is_gh(name) and _pr_publish_args(words) is None and not GH_RUNNERS & set(args)


def _is_pure_filter(words: list[str]) -> bool:
    """A pipe stage that only filters text (`grep`, `wc -l`, `sort`, ...)."""
    if not words or words[0] not in PURE_FILTERS:
        return False
    return not any(
        "$(" in w or "`" in w or "{" in w or "}" in w
        or w.startswith("--pre") or _long_option(w, ("--compress-program",))
        for w in words
    )  # fmt: skip


def _data_outputs(items: list[list[str] | str]) -> list[bool]:
    """For each index, True when the output of items[idx] reaches only pure
    filter stages; computed once, right to left.

    A process substitution (`> >(bash)`) or a pipe into anything else may run
    the text as code.
    """
    stays = [False] * len(items)
    for idx in range(len(items) - 1, -1, -1):
        after = items[idx + 1] if idx + 1 < len(items) else None
        if after == "|":
            stage = items[idx + 2] if idx + 2 < len(items) else None
            stays[idx] = isinstance(stage, list) and _is_pure_filter(stage) and stays[idx + 2]
        else:
            stays[idx] = after != "("
    return stays


def _mentions_publish_text(text: str) -> bool:
    """True when `gh` is followed, anywhere later, by `pr [flags] create|new|edit`.

    Linear time (the hook times out open): one pass over the words after the
    first `gh` token. After a word ending in `pr`, flags (each maybe with one
    value word) may come before the subcommand.
    """
    gh = GH_TOKEN_RE.search(text)
    if gh is None:
        return False
    after_pr = takes_value = False
    for match in TOKEN_RE.finditer(text, gh.end()):
        token = match.group()
        if after_pr:
            if PUBLISH_TOKEN_RE.match(token):
                return True
            if token.startswith("-"):
                takes_value = "=" not in token
                continue
            if takes_value:
                takes_value = False
                continue
        after_pr = PR_TOKEN_RE.fullmatch(token) is not None
        takes_value = False
    return False


def _mentions_publish(words: list[str]) -> bool:
    # Also try the text of each short-option word with a space before each
    # `gh`: `-O'gh pr create ...'`, `-nO'gh pr create ...'`.
    attached = [re.sub(r"gh", r" \g<0>", w[1:], flags=re.I) for w in words if re.match(r"-[A-Za-z]", w)]
    return _mentions_publish_text(" ".join(words + attached))


def _command_option_at(words: list[str], j: int, ps: bool) -> tuple[bool, bool] | None:
    """(is the command flag, takes a value) for the shell option words[j], or
    None when words[j] is not an option (an operand, `-` or `--`)."""
    flag = words[j]
    if flag in ("-", "--") or not flag.startswith("-" if ps else ("-", "+")):
        return None
    if ps:
        opt = flag.lower().lstrip("-")
        if bool(opt) and "command".startswith(opt):
            return True, False
        return False, bool(opt) and any(p.startswith(opt) for p in PS_VALUE_PARAMS)
    if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", flag):
        return True, False
    return False, BASH_VALUE_OPTION_RE.fullmatch(flag) is not None


def _nested_commands(words: list[str]) -> list[tuple[int, str, str]]:
    """(index, tool, CMD) for each `bash|sh|zsh|dash [options] -c CMD` /
    `pwsh [parameters] -Command CMD`.

    The search for the command flag stops at the shell's first operand (a
    script) or at `-` / `--`; option values (`-o pipefail`,
    `-ExecutionPolicy Bypass`) are skipped unless they start with `-`.
    Each option walk is remembered by position, so the search is linear.
    """
    nested = []
    found: dict[tuple[int, bool], int | None] = {}  # option index -> CMD index
    for i, word in enumerate(words):
        name = _command_name(word)
        if name not in SHELLS:
            continue
        ps = name in POWERSHELLS
        j, walked, result = i + 1, [], None
        while j < len(words) - 1:
            if (j, ps) in found:
                result = found[(j, ps)]
                break
            option = _command_option_at(words, j, ps)
            if option is None:
                break
            walked.append(j)
            if option[0]:
                result = j + 1
                break
            j += 2 if option[1] and not words[j + 1].startswith("-") else 1
        for k in walked:
            found[(k, ps)] = result
        if result is not None:
            nested.append((result, "powershell" if ps else "bash", words[result]))
    return nested


def _cd_names(tool: str) -> set[str]:
    """Commands that change (or pop) the directory; `sl` is a PowerShell alias."""
    names = CD_COMMANDS | POP_COMMANDS
    return names | {"sl"} if tool == "powershell" else names


def _apply_cd(words: list[str], cwd: Path | str, tool: str) -> Path | str:
    """Follow a literal `cd DIR`; return a deny message when DIR is unresolvable."""
    first = words[0].lower()
    names = _cd_names(tool)
    later = [w for w in words[1:] if w.lower() in names]
    if first in POP_COMMANDS or later:
        # `popd`, or a cd inside another command (`then cd`, `{ cd`, `builtin cd`).
        return CD_UNRESOLVED.format(words[0] if first in POP_COMMANDS else later[0])
    if first not in names:
        return cwd
    args = words[1:]
    if tool == "powershell":
        if args and args[0].lower() in ("-path", "-literalpath"):
            args = args[1:]
    else:
        while args and CD_OPTION_RE.fullmatch(args[0]):
            args = args[1:]
        if args and args[0] == "--":
            args = args[1:]
    target = args[0] if args else ""
    # PowerShell: any other `-` word is a parameter the gate does not model.
    if not target or target[0] in "$~-":
        return CD_UNRESOLVED.format(" ".join(words[:2]))
    return cwd if isinstance(cwd, str) else cwd / target


def _cd_followed(items: list[list[str] | str], idx: int) -> bool:
    """True when the cd at items[idx] surely runs in this shell (or the shell stops).

    A cd after `&&`, `||`, `|` or `&` may not run or runs in a subshell, and
    so does a cd before `|` or `&`. Before `||`, only `exit`, `return`,
    `true` or `:` may follow (`cd X || exit 1`).
    """
    before = items[idx - 1] if idx else None
    after = items[idx + 1] if idx + 1 < len(items) else None
    if before in ("&&", "||", "|", "&") or after in ("|", "&"):
        return False
    if after == "||":
        guard = items[idx + 2] if idx + 2 < len(items) else None
        return isinstance(guard, list) and guard[0] in CD_GUARDS
    return True


def _body_arg(subcommand: str, args: list[str]) -> tuple[str, str] | None:
    """The body gh uses: ("text" | "file", value), HELP, ("dangling", flag), or None.

    Parsed like gh 2.89.0 / pflag: a value flag takes the next word (or its
    `=value` / attached shorthand value), combined shorthands (`-dfb VALUE`,
    `-dbVALUE`) are split, `--` ends the flags, unknown flags take no value,
    and the last body flag wins. A body flag with no value is "dangling".
    """
    value_flags = (EDIT_VALUE_FLAGS if subcommand == "edit" else CREATE_VALUE_FLAGS) | GH_VALUE_FLAGS
    last: tuple[str, str] | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if tok == "--":
            break
        if tok.startswith("--"):
            name, eq, inline = tok.partition("=")
            if name == "--help" and (not eq or inline in PFLAG_TRUE):
                return HELP
            if name in BODY_FLAGS or name in value_flags:
                if eq:
                    value: str | None = inline
                elif i < len(args):
                    value, i = args[i], i + 1
                else:
                    value = None
                if name in BODY_FLAGS:
                    last = (BODY_FLAGS[name], value) if value is not None else ("dangling", name)
            continue
        if not tok.startswith("-") or tok == "-":
            continue  # a positional argument
        for k in range(1, len(tok)):
            flag, rest = "-" + tok[k], tok[k + 1 :]
            if flag == "-h":
                if not rest.startswith("=") or rest[1:] in PFLAG_TRUE:
                    return HELP
                break  # `-h=false`: help is off and gh runs
            if flag == "-=":
                break  # the rest is the value of the previous boolean
            if flag in BODY_FLAGS or flag in value_flags:
                if rest:
                    value = rest[1:] if rest.startswith("=") else rest
                elif i < len(args):
                    value, i = args[i], i + 1
                else:
                    value = None
                if flag in BODY_FLAGS:
                    last = (BODY_FLAGS[flag], value) if value is not None else ("dangling", flag)
                break
    return last


# -- checks --------------------------------------------------------------------


def _glob_matches(pattern: str, name: str) -> bool:
    """Shell glob match (`*`, `?`, `[...]` as any one character).

    True when the pattern or the name is longer than MAX_NAME (fails closed).
    The pattern splits at `*` into fixed-length runs: the first run must
    match at the start, the last at the end, and each middle run at its
    leftmost place after the previous one (no backtracking).
    """
    if len(pattern) > MAX_NAME or len(name) > MAX_NAME:
        return True
    chars: list[str] = []  # "\0" stands for any one character (no name holds NUL)
    i = 0
    while i < len(pattern):
        close = pattern.find("]", i + 2) if pattern[i] == "[" else -1
        chars.append("\0" if close > 0 or pattern[i] == "?" else pattern[i])
        i = close + 1 if close > 0 else i + 1
    runs = "".join(chars).split("*")
    if len(runs) == 1:
        return len(name) == len(runs[0]) and _run_at(runs[0], name, 0)
    if not _run_at(runs[0], name, 0):
        return False
    pos = len(runs[0])
    for run in runs[1:-1]:
        found = _run_search(run, name, pos)
        if found < 0:
            return False
        pos = found + len(run)
    tail = len(name) - len(runs[-1])
    return tail >= pos and _run_at(runs[-1], name, tail)


def _run_regex(run: str) -> str:
    return ".".join(re.escape(piece) for piece in run.split("\0"))


def _run_at(run: str, name: str, pos: int) -> bool:
    """True when the glob run (NUL: any one character) matches name at pos."""
    if "\0" not in run:
        return name.startswith(run, pos)
    return re.compile(_run_regex(run), re.DOTALL).match(name, pos) is not None


def _run_search(run: str, name: str, pos: int) -> int:
    """Leftmost index at or after pos where the glob run matches, or -1."""
    if "\0" not in run:
        return name.find(run, pos)
    m = re.compile(_run_regex(run), re.DOTALL).search(name, pos)
    return -1 if m is None else m.start()


def _inline_code(words: list[str], k: int) -> bool:
    """True when the interpreter words[k] runs inline code (python `-c`, node `-e` / `-p`).

    Only the interpreter's own options count: parsing stops at python's `-m`,
    at `--` and at the first word that is not an option (the script).
    """
    node = _command_name(words[k]) == "node"
    code, stop, valued = ("ep", "", "rC") if node else ("c", "m", "WX")
    j = k + 1
    while j < len(words) and words[j].startswith("-") and words[j] not in ("-", "--"):
        word = words[j]
        j += 1
        if word.startswith("--"):
            name = word.split("=", 1)[0]
            if node and name in ("--eval", "--print"):
                return True
            if name in INLINE_VALUE_OPTIONS and "=" not in word:
                j += 1
            continue
        for pos, letter in enumerate(word[1:], 2):
            if letter in code:
                return True
            if letter in stop:
                return False
            if letter in valued:
                j += pos == len(word)  # `-W ignore`: the value is the next word
                break
    return False


class _Prior(list):
    """Earlier simple commands of a shell call: (words, cwd) pairs, plus a
    cache of _refers_to results so repeated body-file checks stay linear."""

    def __init__(self) -> None:
        super().__init__()
        self.refs: dict = {}


@lru_cache(maxsize=None)
def _same_dir(a: str, b: str) -> bool:
    """True when directory a may be directory b (b holds the body file).

    Equal normalized paths, an existing a that is the same directory as b (a
    symlink, or another spelling on a case-insensitive file system), or an a
    that is not a directory yet (the same call may create it as a symlink).
    """
    if os.path.normpath(a) == os.path.normpath(b):
        return True
    try:
        return not os.path.isdir(a) or os.path.samefile(a, b)
    except OSError:
        return True  # cannot tell: fail closed


def _glob_names(part: str, base: str, cwd: Path | str, target_dir: Path | None) -> bool:
    """True when the glob word `part` may name the body file `target_dir/base`."""
    last = _basename(part)
    if not _glob_matches(last, base):
        return False
    folder = part[: len(part) - len(last)]
    if (
        any(c in folder for c in GLOB_CHARS)
        or folder.startswith("~")
        or "\\" in folder
        or target_dir is None
    ):
        return True  # a directory the gate cannot compare: fail closed
    if Path(folder).is_absolute():
        return _same_dir(folder, str(target_dir))
    return isinstance(cwd, str) or _same_dir(str(cwd / folder), str(target_dir))


def _word_names(word: str, base: str, cwd: Path | str, target_dir: Path | None) -> bool:
    """True when `word` may name the body file whose basename is `base`."""
    if CODE_WORD_RE.search(word):
        # Code or an attached option value: any substring, or any glob token
        # whose last component matches (its directory cannot be compared).
        return base in word or any(
            any(c in token for c in GLOB_CHARS) and _glob_matches(_basename(token), base)
            for token in CODE_SPLIT_RE.split(word)
        )
    last = _basename(word)
    if last == base or last.endswith("=" + base):  # `pr.md`, `dir/pr.md`, `of=pr.md`
        return True
    # A glob, also after a `name=` prefix (`of=g*.md` is a glob only for bash
    # file names starting with `of=`, but it fails closed).
    parts = [word, word.partition("=")[2]] if "=" in word else [word]
    return any(
        any(c in part for c in GLOB_CHARS) and _glob_names(part, base, cwd, target_dir)
        for part in parts
    )


def _refers_to(prior: _Prior, path: str, target_dir: Path | None) -> bool:
    """True when an earlier command names the body file, may match it with a
    glob, or runs inline interpreter code, which may write any file.

    A word names the file when its last path component (after a `name=` /
    `--opt=` prefix) is the file's basename; a word with blanks or shell
    syntax, or starting with `-`, names it when it contains the basename. A
    glob names it when its last component matches the basename and its
    directory is the body file's directory (or cannot be compared).
    """
    base = _basename(path)
    key = (base, target_dir)
    k, found = prior.refs.get(key, (0, False))
    while not found and k < len(prior):
        words, cwd = prior[k]
        k += 1
        for i, word in enumerate(words):
            if _word_names(word, base, cwd, target_dir) or (
                INLINE_CODE_RE.fullmatch(_basename(word)) and _inline_code(words, i)
            ):
                found = True
                break
    prior.refs[key] = (k, found)
    return found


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
    return data.decode("utf-8-sig", errors="replace"), None


def _closes_an_issue(body: str) -> bool:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_closure_evidence import extract_close_refs

    return bool(extract_close_refs(body))


# Only a comment that starts a line (0-3 spaces; a CommonMark HTML block) can
# hide a heading line, and it runs to `-->` or, unterminated, to the end of the
# body (`<!-->` and `<!--->` are complete comments). A mid-line `<!--` is inline
# raw HTML: a heading line interrupts its paragraph, so it hides nothing.
HTML_COMMENT_RE = re.compile(r"^ {0,3}(?:<!---?>|<!--.*?(?:-->|\Z))", re.S | re.M)
# The opener is 0-3 spaces, then optionally one list marker followed by 1-4
# spaces or a tab (5+ make indented code, not a fence), then a fence run; group 1
# is that prefix, whose length is the opener's column. A
# backtick fence's info string may not contain a backtick (CommonMark), so
# such a line is paragraph text, and a following `<!--` still opens a comment.
FENCE_OPEN_RE = re.compile(
    r"^( {0,3}(?:(?:[-*+]|\d{1,9}[.)])(?: {1,4}|\t))?)(?:(`{3,})(?=[^`]*$)|(~{3,}))"
)


def _strip_fenced_code(text: str) -> str:
    """Drop fenced code blocks; as in CommonMark, an unclosed fence runs to the end."""
    kept: list[str] = []
    fence = None
    column = 0
    in_item = False
    for line in text.split("\n"):
        # Tabs advance to the next multiple of 4, as in CommonMark.
        expanded = line.expandtabs(4)
        if fence is not None and in_item and line.strip() and len(expanded) - len(expanded.lstrip(" ")) < column:
            # A list item ends at a non-blank line indented less than its
            # content column, and its fence ends with it.
            fence = None
        if fence is None:
            match = FENCE_OPEN_RE.match(line)
            if match:
                fence = match.group(2) or match.group(3)
                column = len(match.group(1).expandtabs(4))
                in_item = bool(match.group(1).strip())
            else:
                kept.append(line)
        elif re.match(
            rf"^ {{0,{column + 3}}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$", line
        ):
            # A closer may sit up to 3 spaces past the opener's column, so a
            # fence inside a list item closes at the item's content indent.
            fence = None
    return "\n".join(kept)


def _has_section(body: str, heading: str) -> bool:
    return re.search(rf"^{re.escape(heading)}[ \t]*$", body, re.M) is not None


def _check_body(body: str, tool: str) -> str | None:
    """Return a deny message for one PR body, or None when it passes."""
    body = body.replace("\r\n", "\n")
    # Headings inside fenced code or HTML comments are not rendered, so they
    # do not count. A comment becomes a space, not nothing: GitHub renders
    # `<!-- -->## X` as raw HTML, so the text after it must not start a line.
    visible = HTML_COMMENT_RE.sub(" ", _strip_fenced_code(body))
    missing = [s for s in REQUIRED_SECTIONS if not _has_section(visible, s)]
    if not _has_section(visible, CLOSURE_SECTION) and _closes_an_issue(body):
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
    subcommand: str, args: list[str], cwd: Path | str, prior: _Prior, tool: str
) -> str | None:
    """Deny message for one `gh pr create|new|edit` invocation, or None."""
    body = _body_arg(subcommand, args)
    if body == HELP:
        return None  # gh prints help and publishes nothing.
    if body is None:
        # Title/label/reviewer edits leave the published body unchanged.
        return None if subcommand == "edit" else NO_BODY
    kind, value = body
    if kind == "dangling":
        return (
            f"Blocked: the body flag {value} has no value in this command (for "
            "example a PowerShell `(expression)`), so the PR body cannot be "
            "inspected. Pass the body inline or via a --body-file written in an "
            "earlier tool call."
        )
    if kind == "text":
        if DYNAMIC_BODY_RE.fullmatch(value) or (
            tool == "bash" and BACKTICK_BODY_RE.fullmatch(value)
        ):
            return (
                f"Blocked: the PR body ({value[:80]!r}) comes from a variable or "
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
    if value.startswith("~") or "$" in value or (tool == "bash" and "`" in value):
        return (
            f"Blocked: the PR body file path {value!r} contains a variable, `~` "
            "or a command substitution, which the gate does not expand. Pass a "
            "literal absolute or relative --body-file path."
        )
    target: Path | None = Path(value)
    if not (target.is_absolute() or PureWindowsPath(value).is_absolute()):
        target = None if isinstance(cwd, str) else cwd / target
    if _refers_to(prior, value, None if target is None else target.parent):
        return (
            f"Blocked: an earlier command in this shell call writes or references "
            f"the PR body file {value!r}, but the gate reads the file before the "
            "call runs. Write the body file in a separate tool call first."
        )
    if target is None:
        return str(cwd)  # an earlier cd the gate cannot follow
    text, error = _read_body_file(target, value)
    return error if text is None else _check_body(text, tool)


def _gate_segment(
    words: list[str],
    cwd: Path | str,
    tool: str,
    depth: int,
    prior: _Prior,
    exempt: bool,
    plain: bool,
) -> str | None:
    """Deny message for one simple command, or None. Extends `prior`.

    An `exempt` data command is not parsed for gh invocations; `plain` is
    passed on to nested shells (see _gate).
    """
    if exempt:
        prior.append((words, cwd))
        return None
    recursed = set()
    for index, nested_tool, nested_command in _nested_commands(words):
        if depth < MAX_NESTING:
            recursed.add(index)
            message = _gate(nested_command, cwd, nested_tool, depth + 1, prior, plain)
            if message is not None:
                return message
    invocation = _pr_publish_args(words)
    if invocation is None:
        rest = [w for k, w in enumerate(words) if k not in recursed]
        prior.append((words, cwd))
        return UNPARSED if _mentions_publish(rest) else None
    return _check_invocation(*invocation, cwd, prior, tool)


def _gate(
    command: str,
    cwd: Path | str,
    tool: str = "bash",
    depth: int = 0,
    prior: _Prior | None = None,
    plain: bool = True,
) -> str | None:
    """Return a deny message for one shell command string, or None.

    `prior` collects every earlier simple command, nested shells included, so
    a caller sees what a nested `bash -c` wrote. `plain` is false once this
    call or an enclosing one has an `exec` output redirection or names a
    pager / editor variable: then no heredoc is a data sink and no command is
    an exempt data command.
    """
    if prior is None:
        prior = _Prior()
    # A call that mentions gh is denied at its 1001st command, before any
    # per-command work.
    limit = MAX_SEGMENTS if GH_MENTION_RE.search(command) else None
    try:
        items, unclosed, exec_redirect = _segments(command, tool, plain, limit)
        if exec_redirect and plain:  # `exec 3> >(bash)` may run any later output
            items, unclosed, _ = _segments(command, tool, False, limit)
    except _TooLong:
        return TOO_LONG
    plain = plain and not exec_redirect and PROGRAM_VARS_RE.search(command) is None
    stays = _data_outputs(items)
    bash = tool != "powershell"
    saved: list[Path | str] = []  # bash: cwd at each open `(`
    parens = cases = 0
    lost: str | None = None  # set once a `)` cannot be matched to a subshell
    for idx, item in enumerate(items):
        if item == "(":
            parens += 1
            saved.append(cwd)
        elif item == ")":
            parens = max(parens - 1, 0)
            if bash and (cases or not saved):  # a `case` pattern or a stray `)`
                lost = CD_UNRESOLVED.format(")")
            elif bash:
                cwd = saved.pop()
        elif isinstance(item, list):
            if bash:  # `case` / `esac` as a command word
                head = item[1] if len(item) > 1 and item[0] in KEYWORD_PREFIXES else item[0]
                cases = max(cases + (head == "case") - (head == "esac"), 0)
            exempt = (
                plain
                and not parens
                and stays[idx]
                and _is_data_command(item, tool)
            )
            message = _gate_segment(item, cwd, tool, depth, prior, exempt, plain)
            if message is not None:
                return message
            cwd = _apply_cd(item, cwd, tool)
            if item[0].lower() in _cd_names(tool) and not _cd_followed(items, idx):
                cwd = CD_UNRESOLVED.format(item[0])
        if lost is not None:
            cwd = lost
    if unclosed and _mentions_publish_text(command):
        return UNPARSED  # The scanner lost track; match the raw text.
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
        if GH_MENTION_RE.search(command):
            return _deny(f"Blocked: publication gate error ({exc!r}).")
        return 0
    return 0 if message is None else _deny(message)


if __name__ == "__main__":
    sys.exit(main())
