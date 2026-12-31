"""Bind actual pytest runtime and raw xdist IDs. Never authorize a nonpass."""

import hashlib
import json
import os
import re
import runpy
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

CANARY = "tests.test_ci_hang_canary"
CANARY_REASON = "hang-class canary: runs only under its dedicated CI step (RUN_CI_HANG_CANARY=1); see issue #1021"
CONTRACT = runpy.run_path(str(Path(__file__).with_name("check_backend.py")))

# pytest-xdist writes a warning on the same line as the PASSED record when a
# test emits PytestUnraisableExceptionWarning during teardown. The suffix is
# " <path>.py:<line>: <WarningClass>: <message>"; a node id never has this shape.
_WARNING_SUFFIX = re.compile(r" (?=\S*\.py:\d+: \S*Warning: )")


def _strip_warning_suffix(node):
    return _WARNING_SUFFIX.split(node, maxsplit=1)[0]


def workers(lines):
    rows = {}
    subs = []
    for line in lines:
        if not line.startswith("[gw"):
            continue
        m = re.fullmatch(
            r"\[gw\d+\] +\[ *\d+%\] (PASSED|SKIPPED|XFAIL|XPASS|SUBPASSED(?:\(.*\)|\[.*\])) (tests/.+?\.py::.+)",
            line.rstrip(),
        )
        if not m:
            raise ValueError(f"unexpected worker output: {line}")
        status, node = m.groups()
        node = _strip_warning_suffix(node)
        if status.startswith("SUBPASSED"):
            subs.append(node)
        elif node in rows:
            raise ValueError(f"duplicate worker: {node}")
        else:
            rows[node] = status
    if any(rows.get(n) != "PASSED" for n in subs):
        raise ValueError("subtest without passing parent")
    return rows, len(subs)


def inventory(platform, lines, floor=15513):
    lines = list(lines)
    banners = [line for line in lines if line.startswith("platform ")]
    nodes, _ = workers(lines)
    prefix = f"platform {platform} -- Python 3.11.9, pytest-9.2.0, "
    if len(banners) != 1 or not banners[0].startswith(prefix):
        raise ValueError(f"unexpected pytest runtime: {banners}")
    if len(nodes) < floor:
        raise ValueError(f"incomplete inventory: {len(nodes)} < {floor}")
    return sorted(nodes)


def junit_key(node):
    module, name = node.split(".py::", 1)
    path, bracket, params = name.partition("[")
    parts = path.split("::")
    cls = ".".join([module.replace("/", "."), *parts[:-1]])
    return cls, parts[-1] + bracket + params


def reconcile(platform, lines, xml):
    rows, subs = workers(lines)
    nodes = {junit_key(n): n for n in rows}
    if not nodes or len(nodes) != len(rows):
        raise ValueError("missing or ambiguous worker identities")
    root = ET.fromstring(xml)
    if (
        root.tag != "testsuites"
        or set(root.attrib) - {"name"}
        or len(root) != 1
        or root[0].tag != "testsuite"
    ):
        raise ValueError("unexpected JUnit shape")
    suite = root[0]
    result = {}
    for case in suite:
        key = case.get("classname"), case.get("name")
        collection = key == ("", CANARY)
        node = CANARY if collection else nodes.get(key)
        if (
            case.tag != "testcase"
            or not node
            or node in result
            or set(case.attrib) - {"classname", "name", "time"}
            or (case.text or "").strip()
        ):
            raise ValueError(f"invalid or duplicate JUnit row: {key}")
        status = "COLLECTION_SKIP" if collection else rows[node]
        reason = None
        if status in ("PASSED", "XPASS"):
            if len(case):
                raise ValueError(f"contradictory JUnit pass: {node}")
        else:
            if len(case) != 1 or case[0].tag != "skipped" or len(case[0]):
                raise ValueError(f"missing or malformed skip: {node}")
            skip = case[0]
            reason = skip.get("message")
            typ = {
                "SKIPPED": "pytest.skip",
                "XFAIL": "pytest.xfail",
                "COLLECTION_SKIP": None,
            }[status]
            if (
                skip.get("type") != typ
                or not reason
                or set(skip.attrib) - {"type", "message"}
            ):
                raise ValueError(f"contradictory JUnit skip: {node}")
            if collection:
                reason = skip.text or ""
                if (
                    skip.get("message") != "collection skipped"
                    or not reason.endswith(
                        f"test_ci_hang_canary.py', 46, 'Skipped: {CANARY_REASON}')"
                    )
                    or (platform == "win32" and reason != CONTRACT["CANARY"])
                ):
                    raise ValueError("unexpected collection skip")
                reason = CANARY_REASON
        result[node] = status, reason
    reasons = Counter()
    for line in lines:
        if line.startswith("SKIPPED ["):
            match = re.fullmatch(r"SKIPPED \[([1-9]\d*)\] .+?:\d+: (.+)", line)
            if not match:
                raise ValueError("invalid -rs skip summary")
            reasons[match[2]] += int(match[1])
    if reasons != Counter(
        reason
        for status, reason in result.values()
        if status in ("SKIPPED", "COLLECTION_SKIP")
    ):
        raise ValueError("pytest skip reasons and JUnit disagree")
    counts = Counter(rows.values())
    counts["SKIPPED"] += 1
    skipped = counts["SKIPPED"] + counts["XFAIL"]
    if (
        set(result) != set(rows) | {CANARY}
        or suite.get("failures") != "0"
        or suite.get("errors") != "0"
        or suite.get("tests") != str(len(result) + subs)
        or suite.get("skipped") != str(skipped)
    ):
        raise ValueError("JUnit membership or counters disagree")
    expected = [
        f"{counts[status]} {label}"
        for status, label in [
            ("PASSED", "passed"),
            ("SKIPPED", "skipped"),
            ("XFAIL", "xfailed"),
            ("XPASS", "xpassed"),
        ]
        if counts[status]
    ]
    summaries = [line for line in lines if "subtests passed in " in line]
    pattern = (
        r"=+ "
        + re.escape(", ".join(expected))
        + rf"(?:, \d+ warnings?)?, {subs} subtests passed in [\d.]+s(?: \([\d:]+\))? =+"
    )
    items = [line for line in lines if re.match(r"\d+ workers \[", line)]
    if (
        subs < 880
        or len(summaries) != 1
        or not re.fullmatch(pattern, summaries[0])
        or len(items) != 1
        or not re.fullmatch(rf"[1-9]\d* workers \[{len(rows)} items\]", items[0])
    ):
        raise ValueError("pytest summary or collection count disagrees")
    return result, subs


# Regression snapshot only: Linux job 159713128213, excluding recovered cases.
# Never infer a platform exemption from the current pair.
def linux_debt():
    contract = json.loads(
        Path(__file__).with_name("backend-contract.json").read_text(encoding="utf-8")
    )
    debt = {
        (cls, name): ("XFAIL" if typ == "pytest.xfail" else "SKIPPED", msg)
        for cls, name, group, typ, msg in contract
        if cls
        and group in {"dedicated", "full-deps", "strict-xfail", "toolchain"}
        and name != "test_merged_compose_has_no_gpu_devices"
    }
    for name in (
        "test_pruner_skips_junction_candidate_and_continues",
        "test_junction_nested_in_uncovered_subtree_refused",
        "test_orphan_reconciliation_aborts_when_link_skipped",
    ):
        debt["tests.test_e03b_review_round_fixes", name] = (
            "SKIPPED",
            "mklink /J unavailable on this host",
        )
    debt[
        "tests.draft_room.test_n05e_orphan_input_reconcile.TestN05EOrphanInputReconcile",
        "test_internal_junction_alias_is_skipped_and_row_backed_file_survives",
    ] = (
        "SKIPPED",
        "the deletion-through-internal-junction shape is Windows-specific (mklink /J); CI's ubuntu leg exercises the symlink-skip arms instead",
    )
    debt[
        "tests.test_retrieval_gold_corpus.RetrievalGoldLoaderTests",
        "test_tamper_win32_drive_relative_path_fails_load",
    ] = "SKIPPED", "drive-relative paths (C:foo.md) are a Windows path form"
    debt[
        "tests.test_943_secretscan_walk_robustness",
        "test_walkers_list_junction_lexically_and_never_descend_it",
    ] = (
        "SKIPPED",
        "Windows junctions (_winapi.CreateJunction, no elevation needed) are the Windows shape of the #1038 linked-directory class",
    )
    if len(debt) != 25:
        raise ValueError("review Linux regression snapshot")
    return debt


def compare(windows, linux):
    if not windows or windows.keys() != linux.keys():
        raise ValueError("case membership differs")
    debt = linux_debt()
    xpass = CONTRACT["XPASS"]
    nonpasses = {}
    regressions = []
    for node in sorted(windows):
        outcomes = {"win32": windows[node], "linux": linux[node]}
        ordinary = [leg for leg, (status, _) in outcomes.items() if status == "PASSED"]
        if len(ordinary) == 2:
            continue
        nonpasses[node] = {
            **outcomes,
            "ordinary_pass": ordinary,
            "different": windows[node] != linux[node],
        }
        if node == CANARY:
            continue
        key = junit_key(node)
        for leg, (status, _) in outcomes.items():
            if (
                status == "XPASS"
                and key != xpass
                or (
                    leg == "linux"
                    and status not in ("PASSED", "XPASS")
                    and debt.get(key) != linux[node]
                )
            ):
                regressions.append([leg, node])
    return {
        "strict_qualified": not nonpasses,
        "nonpasses": nonpasses,
        "regressions": regressions,
        "counts": {
            leg: dict(Counter(status for status, _ in data.values()))
            for leg, data in [("win32", windows), ("linux", linux)]
        },
    }


def checkout():
    sha, tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD", "HEAD^{tree}"], text=True
    ).splitlines()
    if sha != os.environ["GITHUB_SHA"] or not all(
        re.fullmatch("[0-9a-f]{40}", x) for x in (sha, tree)
    ):
        raise ValueError("checkout mismatch")
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not all(re.fullmatch("[1-9][0-9]*", x) for x in (run, attempt)):
        raise ValueError("invalid qualification round")
    return f"3.11.9:{sha}:{run}:{attempt}", tree


def evidence(platform, log, xml):
    prefix, tree = checkout()
    raw = Path(log).read_bytes()
    junit = Path(xml).read_bytes()
    lines = raw.decode("utf-8-sig").splitlines()
    nodes = inventory(platform, lines)
    membership = sorted(junit_key(node) for node in nodes)
    if (
        hashlib.sha256(json.dumps(membership).encode()).hexdigest()
        != CONTRACT["MEMBERSHIP"]
    ):
        raise ValueError("review changed suite membership")
    digest = hashlib.sha256(json.dumps(nodes).encode()).hexdigest()
    receipt = f"{prefix}:{digest}"
    binding = hashlib.sha256(
        f"{platform}:{receipt}:{tree}".encode()
        + hashlib.sha256(raw).digest()
        + hashlib.sha256(junit).digest()
    ).hexdigest()
    rows, subs = reconcile(platform, lines, junit)
    return receipt, binding, rows, subs


def main(platform, log, xml):
    if platform not in ("linux", "win32") or sys.platform != platform:
        raise ValueError("wrong runner")
    receipt, binding, rows, subs = evidence(platform, log, xml)
    print(
        f"{platform} pytest workers={len(rows) - 1} subtests={subs} receipt={receipt} evidence={binding}"
    )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"receipt={receipt}", file=output)
        print(f"binding={binding}", file=output)


def verify(mode="--strict"):
    legs = {}
    receipts = {}
    for platform, label in [("win32", "WINDOWS"), ("linux", "LINUX")]:
        folder = Path("pair-input") / platform
        receipt, binding, rows, subs = evidence(
            platform, folder / "pair.log", folder / "pair.xml"
        )
        if (
            os.environ[label + "_RESULT"] != "success"
            or os.environ[label] != receipt
            or os.environ[label + "_BINDING"] != binding
        ):
            raise ValueError(f"unbound evidence: {platform}")
        legs[platform] = rows
        receipts[platform] = {
            "receipt": receipt,
            "binding": binding,
            "subtests_passed": subs,
        }
    # Reapply the independently reviewed Windows regression gate to downloaded bytes.
    windows = Path("pair-input/win32")
    CONTRACT["check"](windows / "pair.xml", windows / "pair.log")
    result = compare(legs["win32"], legs["linux"])
    result["tree"] = checkout()[1]
    result["full_suite_passed"] = result["strict_qualified"]
    result["sources"] = receipts
    result["regression_passed"] = not result["regressions"]
    Path("pair-outcomes.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8"
    )
    print(json.dumps({k: v for k, v in result.items() if k != "nonpasses"}))
    print(
        f"Nonpass identities: {len(result['nonpasses'])}; no skip approvals. See pair-outcomes.json"
    )
    if not result["regression_passed"] or (
        mode != "--regression" and not result["strict_qualified"]
    ):
        raise SystemExit("backend outcome gate rejected")


if __name__ == "__main__":
    if sys.argv[1] == "compare":
        verify(*sys.argv[2:])
    else:
        main(*sys.argv[1:])
