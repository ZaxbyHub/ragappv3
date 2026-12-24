"""Bind actual pytest runtime and raw xdist IDs. Never authorize a nonpass."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def inventory(platform, lines, floor=15462):
    banners = []
    nodes = set()
    for line in lines:
        if line.startswith("platform "):
            banners.append(line)
        m = re.fullmatch(
            r"\[gw\d+\] +\[ *\d+%\] (PASSED|SKIPPED|XFAIL|XPASS|FAILED|ERROR) (tests/.+\.py::.+)",
            line.rstrip(),
        )
        if m:
            status, node = m.groups()
            if status in ("FAILED", "ERROR") or node in nodes:
                raise ValueError(f"failed or duplicate worker row: {node}")
            nodes.add(node)
    prefix = f"platform {platform} -- Python 3.11.9, pytest-9.2.0, "
    if len(banners) != 1 or not banners[0].startswith(prefix):
        raise ValueError(f"unexpected pytest runtime: {banners}")
    if len(nodes) < floor:
        raise ValueError(f"incomplete inventory: {len(nodes)} < {floor}")
    return sorted(nodes)


def main(platform, log):
    if platform not in ("linux", "win32") or sys.platform != platform:
        raise ValueError("wrong runner")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if sha != os.environ["GITHUB_SHA"] or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("checkout mismatch")
    with Path(log).open(encoding="utf-8-sig") as stream:
        nodes = inventory(platform, stream)
    digest = hashlib.sha256(json.dumps(nodes).encode()).hexdigest()
    receipt = ":".join(
        [
            "3.11.9",
            sha,
            os.environ["GITHUB_RUN_ID"],
            os.environ["GITHUB_RUN_ATTEMPT"],
            digest,
        ]
    )
    print(f"{platform} pytest workers={len(nodes)} receipt={receipt}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"receipt={receipt}", file=output)


if __name__ == "__main__":
    main(*sys.argv[1:])
