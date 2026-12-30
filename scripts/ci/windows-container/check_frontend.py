"""Verify the full Vitest JSON receipt, including repeated parameterized titles."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath

# 4,286 identities for #1403. Linux/Windows artifacts 18169493365/18172491178
# agree: two DraftStageArtifact cases added to master c4b0f785, none removed.
# Both suites passed all cases before the prior membership check.
MEMBERSHIP = "6772eb1d95ba9c2000bcbf3f3d8189d94585ce013c5ac34c6ffa5bd428ef2f0f"


WINDOWS_ROOT = PureWindowsPath("C:/src/frontend")


def check(report, root=WINDOWS_ROOT):
    nodes = []
    files = set()
    incomplete = []
    for suite in report["testResults"]:
        try:
            path = type(root)(suite["name"]).relative_to(root).as_posix()
        except ValueError as exc:
            raise SystemExit(f"Unexpected Vitest root: {exc}") from exc
        if (
            path in files
            or suite["status"] != "passed"
            or not suite["assertionResults"]
        ):
            raise SystemExit(f"Duplicate, failed or empty Vitest file: {path}")
        files.add(path)
        for case in suite["assertionResults"]:
            if case["fullName"] != " ".join([*case["ancestorTitles"], case["title"]]):
                raise SystemExit(f"Inconsistent Vitest assertion name in {path}")
            nodes.append((path, case["ancestorTitles"], case["title"]))
            if case["status"] != "passed":
                incomplete.append((path, case["fullName"], case["status"]))
    if hashlib.sha256(json.dumps(sorted(nodes)).encode()).hexdigest() != MEMBERSHIP:
        raise SystemExit(
            f"Review changed Vitest membership: {len(files)} files, {len(nodes)} tests"
        )
    if incomplete:
        raise SystemExit(f"Incomplete Vitest cases: {incomplete[:10]}")
    counts = {
        "numTotalTests": len(nodes),
        "numPassedTests": len(nodes),
        "numPendingTests": 0,
        "numTodoTests": 0,
        "numFailedTests": 0,
        "numFailedTestSuites": 0,
        "numPendingTestSuites": 0,
    }
    for key, expected in counts.items():
        if type(report.get(key)) is not int or report[key] != expected:
            raise SystemExit(f"Invalid Vitest {key}, expected {expected}")
    if report.get("success") is not True or len(nodes) < 4243:
        raise SystemExit("Incomplete frontend suite")
    print(f"frontend files={len(files)} passed={len(nodes)} membership={MEMBERSHIP}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--linux-root", type=PurePosixPath)
    args = parser.parse_args()
    data = json.loads(args.report.read_text(encoding="utf-8"))
    if args.linux_root is None:
        check(data)
    else:
        check(data, args.linux_root)
