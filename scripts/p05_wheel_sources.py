#!/usr/bin/env python3
"""Every locked package must install from a publisher wheel (issue #801).

Run by ci.yml's Native lock install job (Windows and macOS) on the
``pip install --report`` JSON of each documented lock install. The installs
mirror the documented recipes (no ``--only-binary``), so pip could silently
compile a native package whose wheel is missing; this check fails on any
sdist install except the pure-Python packages that publish no wheel at all
(``SDIST_ONLY``).

Usage: ``python scripts/p05_wheel_sources.py REPORT.json [REPORT.json ...]``.
Prints one ``<report>: <name>==<version> installed from <file>`` line per
sdist install and exits 1 with ``FAIL: a locked package installed from an
sdist instead of a wheel``; exits 0 with an ``OK:`` line otherwise.
"""

from __future__ import annotations

import json
import sys

SDIST_ONLY = {"langdetect"}  # pure Python; PyPI lists no wheel


def sdist_installs(paths: list[str]) -> list[str]:
    """One line per package a report shows installed from a non-wheel file."""
    bad = []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            for item in json.load(fh)["install"]:
                name, version = item["metadata"]["name"], item["metadata"]["version"]
                filename = item["download_info"]["url"].rsplit("/", 1)[-1]
                if not filename.endswith(".whl") and name.lower() not in SDIST_ONLY:
                    bad.append(f"{path}: {name}=={version} installed from {filename}")
    return bad


def main(argv: list[str]) -> None:
    if not argv:
        sys.exit("usage: python scripts/p05_wheel_sources.py REPORT.json [REPORT.json ...]")
    bad = sdist_installs(argv)
    if bad:
        print("\n".join(bad))
        sys.exit("FAIL: a locked package installed from an sdist instead of a wheel")
    print("OK: every locked package installed from a wheel (sdist-only allowlist:", sorted(SDIST_ONLY), ")")


if __name__ == "__main__":
    main(sys.argv[1:])
