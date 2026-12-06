#!/usr/bin/env python3
"""Documented install recipes must not mix hashed and unhashed requirements (issue #801 AC4).

A ``pip install`` that names a hash-pinned ``requirements-lock*.txt`` switches
the WHOLE invocation into hash-checking mode, so any other requirement in the
same command that carries no ``--hash`` (``requirements-dev.txt``'s tool
pins, or a bare package argument) aborts the install. CI installs the lock
and the dev tooling in separate commands; the documented recipes must too.

Contract enforced:

  C-INSTALL-RECIPE-1: no single ``pip install`` command in
      ``backend/README.md`` or ``docs/engineering/lockfiles.md`` (scanned in
      that order) names both a ``requirements-lock*.txt`` file and an
      unhashed requirement (any other ``-r`` file, such as
      ``requirements-dev.txt``, or an inline package argument).

Commands are read from fenced code blocks and inline code spans alike; a
trailing backslash continues the command onto the next line. ``pip``,
``pip3``/``pip3.N``, ``python -m pip``/``-mpip`` and ``uv pip`` are matched,
with pip general options allowed before ``install`` and ``bash|sh -c "..."``
descended into. Windows paths (``backend\\requirements-lock.txt``) are
normalized; PowerShell backtick continuations are not joined.

Output: ``FAIL: <doc> mixes hashed and unhashed requirement files in one pip
install`` (plus the offending command) per offender, and one ``FAIL:`` line
per missing or undecodable document, then exit 1; exit 0 when clean.
``--root`` points the gate at another checkout (tests use it).
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import shlex
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DOCS = ("backend/README.md", "docs/engineering/lockfiles.md")
LOCK_GLOB = "requirements-lock*.txt"

# pip GENERAL options that consume the following argument: every general
# option whose optparse ``takes_value()`` is true in pip 24.0 and pip 26.3
# (``pip._internal.cli.cmdoptions.general_group``). They may sit between
# ``pip`` and ``install`` and are also accepted after ``install``.
_GLOBAL_VALUE_OPTIONS = {
    "--cache-dir", "--cert", "--client-cert", "--default-timeout",
    "--exists-action", "--keyring-provider", "--local-log", "--log",
    "--log-file", "--proxy", "--python", "--resume-retries", "--retries",
    "--timeout", "--trusted-host", "--use-deprecated", "--use-feature",
}
# install options whose value is skipped (it names nothing to install).
_VALUE_OPTIONS = _GLOBAL_VALUE_OPTIONS | {
    "-c", "--constraint", "-i", "--index-url", "--extra-index-url",
    "-f", "--find-links", "-t", "--target", "--prefix", "--root",
    "--python-version", "--platform", "--only-binary",
    "--no-binary", "--progress-bar", "--report", "--upgrade-strategy",
}
_SHELL_OPERATORS = set("();<>|&")


_PIP_RE = re.compile(r"^pip(3(\.\d+)?)?$")
_SHELLS = {"bash", "sh", "dash", "zsh"}


def _tokens(segment: str) -> list[str]:
    # Windows recipes write backend\requirements-lock.txt; posix shlex would
    # eat the backslash, so path separators are normalized first. (A line-
    # final backslash continuation is joined before this point.)
    segment = segment.replace("\\", "/")
    lexer = shlex.shlex(segment, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        return list(lexer)
    except ValueError:
        return segment.split()


def _install_args_in(toks: list[str], found: list[list[str]]) -> None:
    for idx, tok in enumerate(toks):
        word = PurePosixPath(tok).name
        if word in _SHELLS and idx + 2 < len(toks) and toks[idx + 1] == "-c":
            _install_args_in(_tokens(toks[idx + 2]), found)
            continue
        if not (_PIP_RE.match(word) or tok == "-mpip"):
            continue
        j = idx + 1
        while j < len(toks) and toks[j].startswith("-"):
            j += 2 if toks[j] in _GLOBAL_VALUE_OPTIONS else 1
        if j >= len(toks) or toks[j] != "install":
            continue
        args: list[str] = []
        for arg in toks[j + 1:]:
            if arg and set(arg) <= _SHELL_OPERATORS:
                break
            args.append(arg)
        found.append(args)


def pip_install_commands(text: str) -> list[tuple[int, list[str]]]:
    """(line number, argument list) for every ``pip install`` in a document.

    Matches ``pip``/``pip3``/``pip3.N`` (also ``python -m pip``,
    ``python -mpip`` and ``uv pip``) with pip general options before
    ``install``, and descends into ``bash|sh -c "..."``. Each
    backtick-delimited segment of a line is scanned on its own, so a
    command never spans an inline code span.
    PowerShell's backtick line continuation is NOT joined (documented
    limitation: write multi-line PowerShell recipes on one line).
    """
    out: list[tuple[int, list[str]]] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        start = i
        line = lines[i]
        while line.rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            line = line.rstrip()[:-1] + " " + lines[i]
        i += 1
        for segment in line.split("`"):
            found: list[list[str]] = []
            _install_args_in(_tokens(segment), found)
            out.extend((start + 1, args) for args in found)
    return out


def classify(args: list[str]) -> tuple[list[str], list[str]]:
    """Split install arguments into (hashed lock files, unhashed requirements)."""
    hashed: list[str] = []
    unhashed: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        value = None
        if arg in ("-r", "--requirement"):
            value = args[i + 1] if i + 1 < len(args) else ""
            i += 2
        elif arg.startswith("--requirement="):
            value = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("-r") and len(arg) > 2 and not arg.startswith("--"):
            value = arg[2:]
            i += 1
        elif arg in _VALUE_OPTIONS:
            i += 2
            continue
        elif arg.startswith("-"):
            i += 1
            continue
        else:
            unhashed.append(arg)
            i += 1
            continue
        if fnmatch.fnmatch(PurePosixPath(value).name, LOCK_GLOB):
            hashed.append(value)
        else:
            unhashed.append(value)
    return hashed, unhashed


def check(root: Path) -> list[str]:
    failures: list[str] = []
    for doc in DOCS:
        path = root / doc
        if not path.is_file():
            failures.append(f"FAIL: {doc} is missing (required install-recipe surface)")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            failures.append(f"FAIL: {doc} is unreadable ({exc})")
            continue
        for lineno, args in pip_install_commands(text):
            hashed, unhashed = classify(args)
            if hashed and unhashed:
                failures.append(
                    f"FAIL: {doc} mixes hashed and unhashed requirement files in one pip install"
                    f" (line {lineno}: pip install {' '.join(args)})"
                )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root to check")
    ns = parser.parse_args(argv)
    failures = check(ns.root)
    if failures:
        for line in failures:
            print(line)
        return 1
    print(f"OK: no documented pip install mixes hashed and unhashed requirements ({', '.join(DOCS)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
