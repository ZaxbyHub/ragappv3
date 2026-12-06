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
      ``INSTALLATION.md`` is scanned too.

  C-INSTALL-RECIPE-2: every ``pip install -r`` in ``INSTALLATION.md`` (the
      native setup guide) names a hash-pinned ``requirements-lock*.txt``
      file, never any other requirement file (``requirements.txt``,
      ``requirements.in``, ...).

Editables (``-e``, ``-eDIR``, ``--editable=DIR``) and ``--group`` /
``--requirements-from-script`` values count as unhashed requirements; the
values of every other value-taking ``pip install`` option are skipped.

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
DOCS = ("backend/README.md", "docs/engineering/lockfiles.md", "INSTALLATION.md")
# Documents whose requirement-file installs must all come from a lock.
LOCK_ONLY_DOCS = ("INSTALLATION.md",)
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
# pip install options that consume the following argument (or carry it
# after "="): every option of ``pip install`` whose optparse
# ``takes_value()`` is true in pip 24.0, 25.0.1, 25.3 or 26.3 (the general
# options above included). Most values name nothing to install and are
# skipped; classify() handles the requirement-carrying ones below.
_VALUE_OPTIONS = _GLOBAL_VALUE_OPTIONS | {
    "-r", "--requirement", "-c", "--constraint", "-e", "--editable",
    "-i", "--index-url", "--extra-index-url", "--pypi-url", "-f", "--find-links",
    "-t", "--target", "--prefix", "--root", "--src", "--source",
    "--source-dir", "--source-directory", "--root-user-action",
    "--python-version", "--platform", "--abi", "--implementation",
    "--only-binary", "--no-binary", "--progress-bar", "--report",
    "--upgrade-strategy", "--global-option", "-C", "--config-settings",
    "--build-constraint", "--group", "--requirements-from-script",
    "--all-releases", "--only-final", "--refresh-package", "--uploaded-prior-to",
}
_REQUIREMENT_FILE_OPTIONS = {"-r", "--requirement"}
# Value options that install something carrying no --hash: an editable, a
# pyproject dependency group, a script's inline dependencies.
_UNHASHED_VALUE_OPTIONS = {"-e", "--editable", "--group", "--requirements-from-script"}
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


def classify(args: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Split install arguments into (hashed lock files, unhashed requirements,
    every ``-r``/``--requirement`` value)."""
    hashed: list[str] = []
    unhashed: list[str] = []
    requirement_files: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--") and "=" in arg:
            opt, value = arg.split("=", 1)
            i += 1
        elif arg in _VALUE_OPTIONS:
            opt, value = arg, args[i + 1] if i + 1 < len(args) else ""
            i += 2
        elif re.match(r"^-[re]\S", arg):
            opt, value = arg[:2], arg[2:]
            i += 1
        elif arg.startswith("-"):
            i += 1
            continue
        else:
            unhashed.append(arg)
            i += 1
            continue
        if opt in _REQUIREMENT_FILE_OPTIONS:
            requirement_files.append(value)
            if fnmatch.fnmatch(PurePosixPath(value).name, LOCK_GLOB):
                hashed.append(value)
            else:
                unhashed.append(value)
        elif opt in _UNHASHED_VALUE_OPTIONS:
            unhashed.append(f"{opt} {value}")
    return hashed, unhashed, requirement_files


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
            hashed, unhashed, requirement_files = classify(args)
            if hashed and unhashed:
                failures.append(
                    f"FAIL: {doc} mixes hashed and unhashed requirement files in one pip install"
                    f" (line {lineno}: pip install {' '.join(args)})"
                )
            elif doc in LOCK_ONLY_DOCS and any(
                not fnmatch.fnmatch(PurePosixPath(value).name, LOCK_GLOB) for value in requirement_files
            ):
                failures.append(
                    f"FAIL: {doc} installs from an unlocked requirement file"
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
    print(
        "OK: no documented pip install mixes hashed and unhashed requirements, and"
        f" {', '.join(LOCK_ONLY_DOCS)} installs only from lockfiles ({', '.join(DOCS)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
