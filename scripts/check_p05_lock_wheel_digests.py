#!/usr/bin/env python3
"""Lock hashes must be the publisher's wheel identities (issue #801 AC1/AC2).

A hash COUNT is only a proxy for platform coverage: a lock can keep the same
number of ``--hash`` lines while one digest is deleted and another, foreign
one is substituted, and the pinned ``uv`` regeneration reads the existing
lock as preferences, so a missing digest can survive a "fixed-point"
regeneration. This gate compares each lock entry's ``--hash`` set to the
files the publisher (PyPI) lists for that exact version.

Contract enforced, per lock (``backend/requirements-lock.txt`` and
``backend/requirements-lock-ci.txt``) and per checked package:

  C-WHEEL-ID-1 (coverage): every publisher wheel for a COVERED platform that
      CPython 3.11 can install has its SHA-256 in the lock entry's hash set.
      Covered platforms are the ones the project documents installs on:
      Linux x86_64/aarch64 (CI, Docker; ``docs/engineering/lockfiles.md``),
      Windows x64 (``win_amd64``; developer workstations) and macOS
      (``INSTALLATION.md`` native setup). A version with no such wheel must
      carry its sdist digest instead.
  C-WHEEL-ID-2 (identity): every ``--hash`` in the lock entry is the digest
      of a file the publisher lists for that version — a substituted digest
      fails even when the hash count is unchanged.

Modes:

  (default, offline)  compares the locks against the committed publisher
      snapshot ``scripts/p05_lock_wheel_digests.json`` (the native wheels:
      ``lancedb``). The snapshot's version must equal the locked version;
      a relock that moves the version must refresh the snapshot. Runs in the
      Quality contracts job with no network.
  --online            fetches ``https://pypi.org/pypi/<name>/<version>/json``
      for EVERY entry of both locks and applies both contracts, and also
      verifies the committed snapshot still equals the publisher metadata.
      Runs in the Backend job's "Verify lockfiles" step, after the uv
      regeneration fixed-point diff.
  --refresh           rewrites the snapshot from PyPI for the locked version.

Every lock line that is not blank, a comment or an option (``--hash``,
``-r``, ...) must be a ``name[extras]==version`` entry the gate can parse;
any other line fails loud (``FAIL: <lock> has an entry the gate cannot
check: <line>``) instead of being skipped unchecked.

``--root DIR`` (default: this checkout) is the repository the gate reads:
the default locks and the snapshot (for the comparison and for
``--refresh``) are taken from it, and a relative ``--lock PATH``
(repeatable; replaces the default lock list, negative controls use it) is
resolved against it. Exit 0 = clean, 1 = violations or an unreadable input
(a missing or undecodable lock, a missing or malformed snapshot; one
``FAIL:`` line each), 2 = publisher metadata unreachable in
``--online``/``--refresh``.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCKS = ("backend/requirements-lock.txt", "backend/requirements-lock-ci.txt")
SNAPSHOT = "scripts/p05_lock_wheel_digests.json"
SNAPSHOT_PACKAGES = ("lancedb",)
PYPI_URL = "https://pypi.org/pypi/{name}/{version}/json"
FETCH_ATTEMPTS = 3
FETCH_TIMEOUT_SECONDS = 30

# PEP 440 version (packaging's VERSION_PATTERN, condensed; case-insensitive).
_VERSION = (
    r"v?(?:\d+!)?\d+(?:\.\d+)*(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?\d*)?"
    r"(?:-\d+|[-_.]?(?:post|rev|r)[-_.]?\d*)?(?:[-_.]?dev[-_.]?\d*)?"
    r"(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?"
)
# One whole lock entry (continuations joined): name[extras]==version, an
# optional ``; marker``, only ``--hash=sha256:<64 hex>`` options, and an
# optional trailing comment. Anything else -- trailing text, another option,
# a sha384/sha512 hash pip would also accept -- makes the entry uncheckable.
# Only the version is case-insensitive: pip registers ``--hash`` and checks
# the ``sha256`` algorithm name case-sensitively. The marker ends where pip's
# requirement-file parser ends it, whatever the quoting: at whitespace + ``#``
# (``COMMENT_RE``) or at a space-separated token starting with ``-``
# (``break_args_options``).
_ENTRY_RE = re.compile(
    rf"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==((?i:{_VERSION}))"
    r"(?:\s*;(?:(?!\s#| -).)*)?"
    r"((?:\s+--hash[= ]sha256:[0-9a-fA-F]{64})*)"
    r"\s*(?:#.*)?$"
)
_HASH_RE = re.compile(r"sha256:([0-9a-fA-F]{64})")


class FetchError(Exception):
    pass


class InputError(Exception):
    """A lock or the snapshot is missing, undecodable or malformed."""


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _read_text(path: Path, what: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise InputError(f"{what} {path} does not exist") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(f"{what} {path} is unreadable ({exc})") from None


def parse_lock(path: Path) -> tuple[list[tuple[str, str, set[str]]], list[str]]:
    """((normalized name, version, sha256 set) per entry, uncheckable lines).

    A line that is not blank, a comment or an option and is not exactly
    ``name[extras]==version [; marker] [--hash=sha256:<hex> ...] [# comment]``
    is returned as uncheckable rather than skipped.
    """
    text = _read_text(path, "lock").replace("\\\n", " ")
    entries = []
    uncheckable = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "-")):
            continue
        match = _ENTRY_RE.match(stripped)
        if not match:
            uncheckable.append(" ".join(stripped.split()))
            continue
        hashes = {h.lower() for h in _HASH_RE.findall(match.group(3))}
        entries.append((normalize(match.group(1)), match.group(2), hashes))
    return entries, uncheckable


def _parse_locks(locks: list[tuple[str, Path]], failures: list[str]) -> dict[str, list]:
    """label -> entries; appends one FAIL per uncheckable line to failures."""
    parsed = {}
    for label, path in locks:
        entries, uncheckable = parse_lock(path)
        failures.extend(f"FAIL: {label} has an entry the gate cannot check: {line}" for line in uncheckable)
        parsed[label] = entries
    return parsed


# ── wheel-tag coverage ───────────────────────────────────────────────────────


def _python_ok(py_tags: list[str], abi_tags: list[str]) -> bool:
    for py in py_tags:
        if py in ("py3", "py311") and "none" in abi_tags:
            return True
        if py == "cp311" and any(abi in ("cp311", "abi3", "none") for abi in abi_tags):
            return True
        minor = re.fullmatch(r"cp3(\d+)", py)
        if minor and int(minor.group(1)) <= 11 and "abi3" in abi_tags:
            return True
    return False


def _platform_ok(plat_tags: list[str]) -> bool:
    for plat in plat_tags:
        if plat in ("any", "win_amd64"):
            return True
        if plat.startswith("macosx_") and plat.endswith(("_x86_64", "_arm64", "_universal2", "_intel")):
            return True
        if plat.startswith("manylinux") and plat.endswith(("_x86_64", "_aarch64")):
            return True
        # pip on a manylinux host also installs the generic tag (the last
        # entry of packaging's sys_tags()); PyPI rejects new uploads of it.
        if plat in ("linux_x86_64", "linux_aarch64"):
            return True
    return False


def covered_wheel(filename: str) -> bool:
    """True for a wheel CPython 3.11 installs on a covered platform."""
    if not filename.endswith(".whl"):
        return False
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return False
    py, abi, plat = (p.split(".") for p in parts[-3:])
    return _python_ok(py, abi) and _platform_ok(plat)


def required_files(files: dict[str, str]) -> dict[str, str]:
    """The publisher files a lock entry must carry (C-WHEEL-ID-1)."""
    wheels = {f: d for f, d in files.items() if covered_wheel(f)}
    if wheels:
        return wheels
    return {f: d for f, d in files.items() if f.endswith((".tar.gz", ".zip"))}


def compare_entry(lock: str, name: str, version: str, hashes: set[str], files: dict[str, str]) -> list[str]:
    failures = []
    required = required_files(files)
    if not required:
        failures.append(
            f"FAIL: {lock} {name}=={version}: the publisher lists no covered-platform "
            "wheel and no sdist, so no digest proves the entry installable"
        )
    for filename, digest in sorted(required.items()):
        if digest.lower() not in hashes:
            failures.append(
                f"FAIL: {lock} {name}=={version} is missing the publisher digest for "
                f"{filename} (sha256:{digest})"
            )
    published = {d.lower() for d in files.values()}
    for digest in sorted(hashes - published):
        failures.append(
            f"FAIL: {lock} {name}=={version} carries sha256:{digest}, which matches no "
            "file the publisher lists for that version"
        )
    return failures


# ── publisher metadata ───────────────────────────────────────────────────────


def fetch_files(name: str, version: str) -> dict[str, str]:
    """filename -> sha256 of every file PyPI lists for name==version."""
    url = PYPI_URL.format(name=name, version=version)
    last: Exception | None = None
    for attempt in range(FETCH_ATTEMPTS):
        try:
            with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as resp:
                data = json.load(resp)
            return {u["filename"]: u["digests"]["sha256"].lower() for u in data["urls"]}
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError) as exc:
            last = exc
            time.sleep(2 ** attempt)
    raise FetchError(f"{url}: {last}")


def _read_snapshot(path: Path) -> dict:
    try:
        data = json.loads(_read_text(path, "publisher snapshot"))
    except json.JSONDecodeError as exc:
        raise InputError(f"publisher snapshot {path} is not valid JSON ({exc})") from None
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, dict) or not all(
        isinstance(r, dict) and isinstance(r.get("version"), str) and isinstance(r.get("files"), dict)
        for r in packages.values()
    ):
        raise InputError(f"publisher snapshot {path} has no packages -> {{version, files}} mapping")
    for name, record in packages.items():
        for filename, digest in record["files"].items():
            if not (isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
                raise InputError(
                    f"publisher snapshot {path} {name} file {filename!r} has digest {digest!r}, "
                    "not a SHA-256 hex string"
                )
    return data


def load_snapshot(path: Path) -> dict:
    """The snapshot's packages; every SNAPSHOT_PACKAGES entry must be present."""
    packages = _read_snapshot(path)["packages"]
    missing = [name for name in SNAPSHOT_PACKAGES if name not in packages]
    if missing:
        raise InputError(
            f"publisher snapshot {path} has no record for {', '.join(missing)}; "
            "run `python scripts/check_p05_lock_wheel_digests.py --refresh`"
        )
    return packages


def _lock_paths(root: Path, overrides: list[str] | None) -> list[tuple[str, Path]]:
    if overrides:
        return [(p, root / p) for p in overrides]
    return [(rel, root / rel) for rel in LOCKS]


def check_offline(locks: list[tuple[str, Path]], snapshot: dict) -> list[str]:
    failures: list[str] = []
    for label, entries in _parse_locks(locks, failures).items():
        for name, record in snapshot.items():
            matches = [e for e in entries if e[0] == normalize(name)]
            if not matches:
                failures.append(f"FAIL: {label} has no {name} entry to check")
                continue
            for _, version, hashes in matches:
                if version != record["version"]:
                    failures.append(
                        f"FAIL: {label} pins {name}=={version} but the publisher snapshot "
                        f"records {record['version']}; run "
                        "`python scripts/check_p05_lock_wheel_digests.py --refresh`"
                    )
                    continue
                failures.extend(compare_entry(label, name, version, hashes, record["files"]))
    return failures


def check_online(locks: list[tuple[str, Path]], snapshot: dict, fetch=None) -> list[str]:
    fetch = fetch or fetch_files
    failures: list[str] = []
    parsed = _parse_locks(locks, failures)
    wanted = sorted({(n, v) for entries in parsed.values() for n, v, _ in entries})
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        published = dict(zip(wanted, pool.map(lambda nv: fetch(*nv), wanted)))
    for label, entries in parsed.items():
        for name, version, hashes in entries:
            failures.extend(compare_entry(label, name, version, hashes, published[(name, version)]))
    for name, record in snapshot.items():
        key = (normalize(name), record["version"])
        files = published.get(key) or fetch(*key)
        if files != record["files"]:
            failures.append(
                f"FAIL: scripts/p05_lock_wheel_digests.json {name}=={record['version']} "
                "no longer equals the publisher's file list; run --refresh and review the diff"
            )
    return failures


def refresh(locks: list[tuple[str, Path]], path: Path, fetch=None) -> list[str]:
    fetch = fetch or fetch_files
    data = _read_snapshot(path)
    failures: list[str] = []
    parsed = _parse_locks(locks, failures)
    if failures:
        return failures
    for name in SNAPSHOT_PACKAGES:
        versions = {v for entries in parsed.values() for n, v, _ in entries if n == normalize(name)}
        if len(versions) != 1:
            return [f"FAIL: the locks pin {name} at {sorted(versions) or 'no version'}; expected exactly one"]
        version = versions.pop()
        data["packages"][name] = {"version": version, "files": dict(sorted(fetch(name, version).items()))}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--online", action="store_true", help="compare every lock entry against live PyPI metadata")
    mode.add_argument("--refresh", action="store_true", help="rewrite the publisher snapshot from PyPI")
    parser.add_argument("--lock", action="append", help="lock file to check (repeatable; default: both backend locks)")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    ns = parser.parse_args(argv)
    locks = _lock_paths(ns.root, ns.lock)
    snapshot = ns.root / SNAPSHOT
    try:
        if ns.refresh:
            failures = refresh(locks, snapshot)
        elif ns.online:
            failures = check_online(locks, load_snapshot(snapshot))
        else:
            failures = check_offline(locks, load_snapshot(snapshot))
    except InputError as exc:
        print(f"FAIL: {exc}")
        return 1
    except FetchError as exc:
        print(f"FAIL: publisher metadata unreachable: {exc}")
        return 2
    if failures:
        for line in failures:
            print(line)
        return 1
    labels = ", ".join(label for label, _ in locks)
    if ns.refresh:
        print(f"OK: refreshed {SNAPSHOT} from PyPI")
    elif ns.online:
        print(
            f"OK: every entry of {labels} carries every covered-platform publisher digest "
            "and only digests the publisher lists (live PyPI)"
        )
    else:
        print(f"OK: {', '.join(SNAPSHOT_PACKAGES)} digests in {labels} match the publisher snapshot")
    return 0


if __name__ == "__main__":
    sys.exit(main())
