#!/usr/bin/env python3
"""Every requirement CI installs with pip must be ``==``-pinned (issue #801 AC3).

CI's tool installs used to float: ``pip install -r requirements-dev.txt``
pulled ``ruff>=...,<1.0`` (a range) and the Backend job ran a bare
``pip install pytest-xdist``, so the linter and test runner CI judged a PR
with could change between two runs of the same commit.

Contract enforced:

  C-CI-PINS-1: every ``pip install`` in ``.github/workflows/ci.yml`` installs
      only DIRECT requirements that are ``name==version`` pins. (Their
      transitive dependencies are not policed: the dev tooling is pinned, not
      hash-locked.) Inline requirement arguments are checked directly; every
      ``-r``/``--requirement <file>`` is FOLLOWED (resolved against the
      step's working-directory — the step's own, else the job's
      ``defaults.run.working-directory``, else the workflow-level one, else
      the repository root),
      including nested ``-r`` lines inside requirement files (resolved
      against the including file's directory, as pip does). Following the
      references rather than grepping one file keeps the check valid if CI
      moves to a different (for example a hashed) dev lock.

Constraint files (``-c``) only restrict versions and install nothing, so
they are not policed. Editable/URL/VCS requirements, ``$VAR`` expansions and
missing requirement files fail closed: the gate cannot prove they are pinned.

The Quality contracts job has no YAML parser installed, so ``ci.yml`` is read
with a small stdlib block-YAML reader that understands the subset GitHub
workflows use (block mappings, sequences of mappings, ``|``/``>`` block
scalars). Shapes it cannot read (anchors/aliases, tab indentation, flow-style
``{...}``/``[...]`` values anywhere under ``jobs``, non-literal
working-directories) fail loud
rather than silently skipping steps; ``backend/tests/test_p05_ci_tool_pins.py``
cross-checks the reader against PyYAML on the committed workflow.

Output: one ``FAIL: ci.yml installs unpinned requirement <req> (...)`` line
per offending requirement, first in workflow order, then exit 1. A missing
or undecodable ``ci.yml`` or requirements file is one ``FAIL:`` line and
exit 1, never a traceback. Exit 0 when clean. ``--root`` points the gate at
another checkout (tests use it).
"""

from __future__ import annotations

import argparse
import re
import shlex
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/ci.yml"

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
# options above included).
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
# Value options whose value is itself something to install that the gate
# cannot prove pinned (a pyproject dependency group, a script's inline deps).
_OPAQUE_REQUIREMENT_OPTIONS = {"--group", "--requirements-from-script"}
_SHELL_OPERATORS = set("();<>|&")

# name[extras]==version [; marker] — a single exact pin, no wildcard.
_PINNED_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[^\]]*\])?\s*==\s*[A-Za-z0-9][A-Za-z0-9.+!_-]*\s*(;.*)?$"
)


class UnreadableWorkflow(Exception):
    """ci.yml uses a YAML shape the stdlib reader refuses to guess at."""


class FlowValue(str):
    """A flow-style (``{...}``/``[...]``) value kept as raw text.

    Tolerated outside ``jobs`` (``on: push: branches: [master]``); anywhere
    inside ``jobs`` it raises UnreadableWorkflow, because a flow-style step,
    step list or step value could hide a ``run``/``working-directory`` the
    reader would otherwise silently skip.
    """


def _value(raw: str) -> str:
    text = _strip_comment(raw).strip()
    return FlowValue(text) if text[:1] in ("{", "[") else _scalar(raw)


# ── minimal block-YAML reader ────────────────────────────────────────────────


def _strip_comment(value: str) -> str:
    quote = None
    for i, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or value[i - 1] in " \t"):
            return value[:i].rstrip()
    return value.rstrip()


def _scalar(value: str) -> str:
    value = _strip_comment(value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        inner = value[1:-1]
        return inner.replace("''", "'") if value[0] == "'" else inner
    return value


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_skippable(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _block_scalar(lines: list[str], i: int, parent_indent: int, header: str):
    """Read a ``|``/``>`` block scalar whose content starts at lines[i]."""
    body: list[str] = []
    while i < len(lines) and (not lines[i].strip() or _indent(lines[i]) > parent_indent):
        body.append(lines[i])
        i += 1
    while body and not body[-1].strip():
        body.pop()
    nonblank = [ln for ln in body if ln.strip()]
    base = min((_indent(ln) for ln in nonblank), default=0)
    text_lines = [ln[base:] if ln.strip() else "" for ln in body]
    if header.startswith(">"):
        folded: list[str] = []
        for ln in text_lines:
            if folded and ln and not ln.startswith(" ") and folded[-1] and not folded[-1].startswith(" "):
                folded[-1] += " " + ln
            else:
                folded.append(ln)
        text_lines = folded
    return "\n".join(text_lines) + "\n", i


def _parse_mapping_entry(lines, i, indent, text, mapping):
    """Parse ``key: value`` (text already stripped of indent) into mapping."""
    if text.startswith(("&", "*")) or re.search(r":\s+[&*]", text):
        raise UnreadableWorkflow(f"anchors/aliases are not supported (line {i + 1})")
    match = re.match(r"^([^:#'\"][^:]*?|'[^']*'|\"[^\"]*\"):(?:\s+(.*))?$", text)
    if not match:
        raise UnreadableWorkflow(f"cannot read line {i + 1}: {text!r}")
    key = _scalar(match.group(1))
    rest = match.group(2) or ""
    rest_clean = _strip_comment(rest).strip()
    i += 1
    if rest_clean[:1] in ("|", ">"):
        mapping[key], i = _block_scalar(lines, i, indent, rest_clean)
        return i
    if rest_clean:
        mapping[key] = _value(rest)
        return i
    while i < len(lines) and _is_skippable(lines[i]):
        i += 1
    if i < len(lines) and (
        _indent(lines[i]) > indent
        or (_indent(lines[i]) == indent and lines[i].lstrip().startswith("- "))
    ):
        mapping[key], i = _parse_block(lines, i, _indent(lines[i]))
    else:
        mapping[key] = None
    return i


def _parse_block(lines: list[str], i: int, indent: int):
    while i < len(lines) and _is_skippable(lines[i]):
        i += 1
    if i < len(lines) and lines[i].lstrip().startswith("- ") and _indent(lines[i]) == indent:
        seq: list = []
        while i < len(lines):
            if _is_skippable(lines[i]):
                i += 1
                continue
            if _indent(lines[i]) != indent or not lines[i].lstrip().startswith("- "):
                break
            item_text = lines[i].lstrip()[2:]
            item_indent = indent + 2 + (len(item_text) - len(item_text.lstrip(" ")))
            item_text = item_text.lstrip(" ")
            if item_text[:1] in ("{", "["):
                seq.append(_value(item_text))
                i += 1
            elif re.match(r"^[^\s#'\"][^:]*:(\s|$)", item_text) or re.match(r"^['\"][^'\"]*['\"]:(\s|$)", item_text):
                item: dict = {}
                i = _parse_mapping_entry(lines, i, item_indent, item_text, item)
                while i < len(lines):
                    if _is_skippable(lines[i]):
                        i += 1
                        continue
                    if _indent(lines[i]) != item_indent or lines[i].lstrip().startswith("- "):
                        break
                    i = _parse_mapping_entry(lines, i, item_indent, lines[i].strip(), item)
                seq.append(item)
            else:
                seq.append(_value(item_text))
                i += 1
        return seq, i
    mapping: dict = {}
    while i < len(lines):
        if _is_skippable(lines[i]):
            i += 1
            continue
        line_indent = _indent(lines[i])
        if line_indent < indent:
            break
        if line_indent > indent:
            raise UnreadableWorkflow(f"unexpected indentation at line {i + 1}")
        if lines[i].lstrip().startswith("- "):
            break
        i = _parse_mapping_entry(lines, i, indent, lines[i].strip(), mapping)
    return mapping, i


def load_workflow(text: str) -> dict:
    if "\t" in text:
        raise UnreadableWorkflow("tab characters are not supported")
    lines = [ln for ln in text.splitlines() if ln.strip() != "---"]
    data, _ = _parse_block(lines, 0, 0)
    if not isinstance(data, dict):
        raise UnreadableWorkflow("workflow root is not a mapping")
    return data


# ── pip install extraction ───────────────────────────────────────────────────


def _shell_lines(script: str) -> list[str]:
    return script.replace("\\\n", " ").splitlines()


def _tokens(line: str) -> list[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        return list(lexer)
    except ValueError:
        return line.split()


_PIP_RE = re.compile(r"^pip(3(\.\d+)?)?$")
_SHELLS = {"bash", "sh", "dash", "zsh"}


def _install_args_in(toks: list[str], found: list[list[str]]) -> None:
    for idx, tok in enumerate(toks):
        word = PurePosixPath(tok).name
        if word in _SHELLS and idx + 2 < len(toks) and toks[idx + 1] == "-c":
            # bash -c "pip install ..." — scan the inline script too.
            for line in _shell_lines(toks[idx + 2]):
                _install_args_in(_tokens(line), found)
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


def pip_install_args(script: str) -> list[list[str]]:
    """The argument lists of every ``pip install`` invocation in a run script.

    Matches ``pip``/``pip3``/``pip3.N`` (also as ``python -m pip``,
    ``python -mpip`` and ``uv pip``), with pip general options allowed between ``pip`` and
    ``install`` (``pip -q install``, ``pip --cache-dir D install``), and
    descends into ``bash|sh -c "<script>"`` arguments. Not followed: other
    indirection (``eval``, scripts the step calls, variables holding a pip
    command) — keep CI's installs inline in ci.yml.
    """
    found: list[list[str]] = []
    for line in _shell_lines(script):
        _install_args_in(_tokens(line), found)
    return found


def _split_args(args: list[str]):
    """Yield ("req"|"file"|"editable"|"opaque", value) from pip install arguments."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--") and "=" in arg:
            opt, value = arg.split("=", 1)
            i += 1
        elif arg in _VALUE_OPTIONS:
            opt, value = arg, args[i + 1] if i + 1 < len(args) else ""
            i += 2
        elif re.match(r"^-[rce]\S", arg):
            opt, value = arg[:2], arg[2:]
            i += 1
        elif arg.startswith("-"):
            i += 1
            continue
        else:
            yield "req", arg
            i += 1
            continue
        if opt in ("-r", "--requirement"):
            yield "file", value
        elif opt in ("-e", "--editable"):
            yield "editable", value
        elif opt in _OPAQUE_REQUIREMENT_OPTIONS:
            yield "opaque", f"{opt} {value}"


def _requirement_lines(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8").replace("\\\n", " ")
    out = []
    for raw in text.splitlines():
        line = _strip_comment(raw).strip()
        if line:
            out.append(line)
    return out


def _is_pinned(req: str) -> bool:
    if "$" in req:
        return False
    return bool(_PINNED_RE.match(req.strip()))


def _rel(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def check_requirement_file(root: Path, path: Path, where: str, seen: set, out: list[str]) -> None:
    label = _rel(root, path)
    if label in seen:
        return
    seen.add(label)
    if not path.is_file():
        out.append(f"FAIL: ci.yml installs from missing requirements file {label} ({where})")
        return
    try:
        lines = _requirement_lines(path)
    except (OSError, UnicodeDecodeError) as exc:
        out.append(f"FAIL: ci.yml installs from unreadable requirements file {label} ({where}: {exc})")
        return
    for line in lines:
        if line.startswith("-"):
            toks = line.split()
            for kind, value in _split_args(toks):
                if kind == "file":
                    check_requirement_file(root, path.parent / value, where, seen, out)
                elif kind in ("editable", "opaque"):
                    shown = f"-e {value}" if kind == "editable" else value
                    out.append(
                        f"FAIL: ci.yml installs unpinned requirement {shown} "
                        f"({where} via {label})"
                    )
            continue
        req = re.split(r"\s+--", line, maxsplit=1)[0].strip()
        if not _is_pinned(req):
            out.append(f"FAIL: ci.yml installs unpinned requirement {req} ({where} via {label})")


def _reject_flow(node, path: str) -> None:
    if isinstance(node, FlowValue):
        raise UnreadableWorkflow(f"flow-style value at {path} ({node[:40]!r}); use block style inside jobs")
    if isinstance(node, dict):
        for key, value in node.items():
            _reject_flow(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _reject_flow(value, f"{path}[{i}]")


def _defaults_wd(node: dict, where: str) -> str | None:
    """``defaults.run.working-directory`` of the workflow or a job, or None."""
    if "defaults" not in node:
        return None
    defaults = node["defaults"]
    run = defaults.get("run") if isinstance(defaults, dict) else None
    if not isinstance(defaults, dict) or (run is not None and not isinstance(run, dict)):
        raise UnreadableWorkflow(f"{where} defaults is not a block mapping")
    wd = (run or {}).get("working-directory")
    if wd is not None and (not isinstance(wd, str) or "${{" in wd or not wd.strip()):
        raise UnreadableWorkflow(f"{where} defaults.run.working-directory {wd!r} is not a literal path")
    return wd


def check(root: Path) -> tuple[list[str], int]:
    """Return (failure lines, number of pip installs inspected)."""
    workflow = root / WORKFLOW
    try:
        text = workflow.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise UnreadableWorkflow(f"{workflow} does not exist") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise UnreadableWorkflow(f"{workflow} cannot be read: {exc}") from None
    data = load_workflow(text)
    jobs = data.get("jobs") or {}
    if not isinstance(jobs, dict):
        raise UnreadableWorkflow(f"jobs is not a block mapping ({jobs!r:.40})")
    _reject_flow(jobs, "jobs")
    workflow_wd = _defaults_wd(data, "workflow")
    failures: list[str] = []
    seen_files: set[str] = set()
    installs = 0
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            raise UnreadableWorkflow(f"job {job_id!r} is not a block mapping")
        job_wd = _defaults_wd(job, f"job {job_id!r}") or workflow_wd or "."
        steps = job.get("steps") or []
        if not isinstance(steps, list):
            raise UnreadableWorkflow(f"job {job_id!r} steps is not a block sequence")
        for n, step in enumerate(steps):
            if not isinstance(step, dict):
                raise UnreadableWorkflow(f"job {job_id!r} steps[{n}] is not a block mapping")
            run = step.get("run")
            if run is not None and not isinstance(run, str):
                raise UnreadableWorkflow(f"job {job_id!r} steps[{n}] run is not a string")
            if not run:
                continue
            step_wd = step.get("working-directory")
            if step_wd is not None and not isinstance(step_wd, str):
                raise UnreadableWorkflow(f"job {job_id!r} steps[{n}] working-directory is not a string")
            if step_wd is not None and ("${{" in step_wd or not step_wd.strip()):
                raise UnreadableWorkflow(f"job {job_id!r} step working-directory {step_wd!r} is not a literal path")
            wd = root / (step_wd or job_wd)
            where = f"job {job_id!r} step {step.get('name') or '<unnamed>'!r}"
            for args in pip_install_args(run):
                installs += 1
                for kind, value in _split_args(args):
                    if kind == "file":
                        check_requirement_file(root, wd / value, where, seen_files, failures)
                    elif kind == "editable":
                        failures.append(f"FAIL: ci.yml installs unpinned requirement -e {value} ({where})")
                    elif kind == "opaque" or not _is_pinned(value):
                        failures.append(f"FAIL: ci.yml installs unpinned requirement {value} ({where})")
    return failures, installs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root to check")
    ns = parser.parse_args(argv)
    try:
        failures, installs = check(ns.root)
    except UnreadableWorkflow as exc:
        print(f"FAIL: {WORKFLOW} is unreadable by this gate ({exc})")
        return 1
    if installs == 0:
        # Plain ASCII: a non-UTF-8 console (Windows cp1252/cp437) raises
        # UnicodeEncodeError on the em dash and the FAIL line is lost.
        print(f"FAIL: no pip install found in {WORKFLOW} - parser or workflow drift")
        return 1
    if failures:
        for line in failures:
            print(line)
        return 1
    print(f"OK: all {installs} pip installs in {WORKFLOW} install ==-pinned requirements")
    return 0


if __name__ == "__main__":
    sys.exit(main())
