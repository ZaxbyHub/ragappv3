"""Verify the full Vitest JSON receipt, including repeated parameterized titles."""

import hashlib
import json
import sys
from pathlib import Path, PureWindowsPath

# Sorted (relative path, ancestor titles, title) multiset at master 62ae798
# with the restored TranscriptPane test's obsolete SKIPPED suffix removed.
MEMBERSHIP = "7ed977dfabbc3494750ffed607d545a078f5f9a5c9dfd3470f9fef0d3b8da0cf"


def check(report):
    nodes = []
    files = set()
    incomplete = []
    for suite in report["testResults"]:
        path = PureWindowsPath(suite["name"]).relative_to("C:/src/frontend").as_posix()
        if (
            path in files
            or suite["status"] != "passed"
            or not suite["assertionResults"]
        ):
            raise SystemExit(f"Duplicate, failed or empty Vitest file: {path}")
        files.add(path)
        for case in suite["assertionResults"]:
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
    if report.get("success") is not True or len(nodes) < 4240:
        raise SystemExit("Incomplete frontend suite")
    print(f"frontend files={len(files)} passed={len(nodes)} native_exit=0")


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
