"""Windows regression check, NOT approval of remaining debt or Linux proof.

Contract columns: JUnit class, name, category, skip type and message at
master aa70a2124dc49d7dea12cf239826402083d0302e (artifact 17539983979).
Review changes against both platforms; do not auto-refresh the snapshot.
"""

import hashlib
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

# 16,164 worker identities for PR #1562, covering the new
# backend/tests/test_general_chat_streaming_linearity.py and stream-filter
# regression coverage. Derived from the archived 16,162-node Linux pair
# inventory for head a5815490 (run 53195906249, job 164731997111,
# artifact ragapp-backend-linux-pair-1 id 18424658037) plus the two added
# regression nodes. CI verifies this membership at the head under test;
# no skip approval.
MEMBERSHIP = "1797a1139bd87a049b77b33cb50fce55b83cedd1eab8e8343cf8d2fb58097812"
CANARY = "('C:\\\\src\\\\backend\\\\tests\\\\test_ci_hang_canary.py', 46, 'Skipped: hang-class canary: runs only under its dedicated CI step (RUN_CI_HANG_CANARY=1); see issue #1021')"
XPASS = (
    "tests.test_auth_service_async_adversarial.TestAsyncVerifyPasswordThreadPoolExhaustion",
    "test_thread_pool_exhaustion_many_concurrent_calls",
)


def require(ok, detail):
    if not ok:
        raise SystemExit(f"REJECT Windows backend: {detail}")


# pytest-xdist can append a warning to the PASSED line when a test emits
# PytestUnraisableExceptionWarning during teardown:
# " <path>.py:<line>: <WarningClass>: <message>". A node id never has this shape.
_WARNING_SUFFIX = re.compile(r" (?=\S*\.py:\d+: \S*Warning: )")


def _strip_warning_suffix(text):
    return _WARNING_SUFFIX.split(text, maxsplit=1)[0]


def check(xml, log):
    data = Path(__file__).with_name("backend-contract.json")
    rows = json.loads(data.read_text(encoding="utf-8"))
    baseline = {(c, t): (group, typ, msg) for c, t, group, typ, msg in rows}
    bash = {k for k, v in baseline.items() if v[0] == "require-bash"}
    require(len(bash) == 17 and len(rows) == len(baseline) == 80, "incomplete contract")
    root = ET.parse(xml).getroot()
    require(
        root.tag == "testsuites" and len(root) == 1 and root[0].tag == "testsuite",
        "JUnit shape",
    )
    suite = root[0]
    require(
        suite.get("failures") == suite.get("errors") == "0",
        "nonzero or absent error counts",
    )
    outcomes = {}
    debt = Counter()
    for case in suite:
        key = case.get("classname"), case.get("name")
        require(
            case.tag == "testcase"
            and key[1]
            and key[0] is not None
            and key not in outcomes,
            f"bad or duplicate {key}",
        )
        if not key[0]:
            require(
                len(case) == 1 and case[0].text == CANARY,
                "unexpected collection result",
            )
        if not len(case):
            outcomes[key] = "PASSED"
            continue
        require(len(case) == 1 and case[0].tag == "skipped", f"bad outcome: {key}")
        reason = case[0].get("type"), case[0].get("message")
        require(
            key in baseline and baseline[key][1:] == reason,
            f"unreviewed skip or xfail: {key}",
        )
        debt[baseline[key][0]] += 1
        outcomes[key] = "XFAIL" if reason[0] == "pytest.xfail" else "SKIPPED"
    # Collection skips have no worker record and are outside MEMBERSHIP.
    require(
        outcomes.get(("", "tests.test_ci_hang_canary")) == "SKIPPED",
        "missing hang canary collection skip",
    )
    missing = sorted(k for k in bash if outcomes.get(k) != "PASSED")
    require(not missing, f"Bash cases not passed: {missing}")
    binary = ("tests.test_b14_deadlines_supplemental", "test_nul_heavy_binary_fails_accurately")
    require(outcomes.get(binary) == "PASSED", "binary SQL fixture did not pass")
    recovered = (
        (
            "tests.test_csrf_adversarial.TestCSRFForgery",
            "test_token_with_unicode_homoglyphs",
        ),
        (
            "tests.test_concurrent_vault_requests.TestPreMigrationConcurrentVaultRequests",
            "test_pre_migration_behaviour_causes_pool_exhaustion",
        ),
        (
            "tests.test_migrate_embeddings_dim.TestDetectStoredDim",
            "test_corrupt_index_returns_none_when_real_lancedb_unavailable",
        ),
        (
            "tests.test_config_alignment.TestAdminSecretTokenDefault",
            "test_admin_secret_token_defaults_to_empty_string",
        ),
        (
            "tests.test_config_alignment.TestConfigAdversarial",
            "test_admin_secret_token_empty_by_default",
        ),
        (
            "tests.test_image_processor.TestProcessImageGracefulDegradation",
            "test_no_pil_no_tesseract_error_message",
        ),
    )
    for key in recovered:
        require(outcomes.get(key) == "PASSED", f"recovered fixture did not pass: {key}")
    require(suite.get("skipped") == str(sum(debt.values())), "skip total")
    nodes = sorted(k for k in outcomes if k[0])
    require(
        hashlib.sha256(json.dumps(nodes).encode()).hexdigest() == MEMBERSHIP,
        "review changed suite membership",
    )
    # JUnit drops passing subtests and presents XPASS as success. Cross-check
    # actual worker records, not the pytest command echo or the aggregate floor.
    observed = {}
    subtests = []
    for line in Path(log).read_text(encoding="utf-8-sig").splitlines():
        m = re.fullmatch(
            r"\[gw\d+\] +\[ *\d+%\] (PASSED|SKIPPED|XFAIL|XPASS|FAILED|ERROR) (tests/.+?)[.]py::(.+)",
            line.rstrip(),
        )
        if not m:
            subtests.extend(re.findall(r"(\d+) subtests passed in ", line))
            continue
        status, module, name = m.groups()
        name = _strip_warning_suffix(name)
        cls = module.replace("/", ".")
        if "::" in name.partition("[")[0]:
            extra, name = name.split("::", 1)
            cls += "." + extra
        key = cls, name
        require(key not in observed, f"duplicate worker record: {key}")
        require(status != "XPASS" or key == XPASS, f"new XPASS: {key}")
        observed[key] = "PASSED" if status == "XPASS" else status
    require(
        len(subtests) == 1
        and int(subtests[0]) >= 880
        and int(suite.get("tests", "0")) == len(outcomes) + int(subtests[0]),
        "subtest accounting",
    )
    require(
        len(observed) == len(nodes)
        and all(observed.get(k) == outcomes[k] for k in nodes),
        "worker log and JUnit disagree",
    )
    print(
        f"Bash passed={len(bash)} matched={len(nodes)} existing debt={dict(debt)}; separate same-SHA Linux review required"
    )


if __name__ == "__main__":
    check(*sys.argv[1:])
