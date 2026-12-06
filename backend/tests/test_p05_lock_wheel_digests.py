"""Issue #801 AC1/AC2: lock hashes are the publisher's wheel identities.

Drives ``scripts/check_p05_lock_wheel_digests.py`` as CI does (subprocess,
repo-root cwd) against the committed locks and against temp copies with the
Windows wheel digest deleted or substituted, and unit-tests the ``--online``
comparison with an injected publisher listing (no network in tests).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_p05_lock_wheel_digests.py"
SNAPSHOT = REPO / "scripts" / "p05_lock_wheel_digests.json"
LOCKS = ("backend/requirements-lock.txt", "backend/requirements-lock-ci.txt")

_spec = importlib.util.spec_from_file_location("check_p05_lock_wheel_digests", SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _windows_wheel() -> tuple[str, str]:
    files = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["packages"]["lancedb"]["files"]
    [(name, digest)] = [(f, d) for f, d in files.items() if f.endswith("-win_amd64.whl")]
    return name, digest


def _lancedb_hashes(text: str) -> list[str]:
    block = re.search(r"^lancedb==(?:[^\n]*\\\n)*[^\n]*", text, re.MULTILINE).group(0)
    hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})", block)
    assert hashes, "lancedb entry has no hashes"
    return hashes


def test_gate_green_on_committed_locks():
    proc = _run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK:" in proc.stdout


def test_snapshot_pins_the_locked_version_and_its_windows_wheel():
    record = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["packages"]["lancedb"]
    wheel, digest = _windows_wheel()
    assert wheel.startswith(f"lancedb-{record['version']}-")
    for lock in LOCKS:
        text = (REPO / lock).read_text(encoding="utf-8")
        assert f"\nlancedb=={record['version']} " in text, lock
        assert digest in _lancedb_hashes(text), f"{lock} lacks the published {wheel} digest"


@pytest.mark.parametrize("lock", LOCKS)
def test_deleted_windows_digest_fails(lock, tmp_path):
    wheel, digest = _windows_wheel()
    lines = (REPO / lock).read_text(encoding="utf-8").splitlines(keepends=True)
    idx = next(i for i, ln in enumerate(lines) if digest in ln)
    removed = lines.pop(idx)
    if not removed.rstrip().endswith("\\"):
        # the deleted digest ended the entry: drop the now-dangling continuation
        lines[idx - 1] = lines[idx - 1].rstrip().rstrip("\\").rstrip() + "\n"
    copy = tmp_path / Path(lock).name
    copy.write_text("".join(lines), encoding="utf-8")
    assert digest not in _lancedb_hashes(copy.read_text(encoding="utf-8"))

    proc = _run("--lock", str(copy))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"is missing the publisher digest for {wheel}" in proc.stdout


@pytest.mark.parametrize("lock", LOCKS)
def test_substituted_windows_digest_fails_with_unchanged_count(lock, tmp_path):
    wheel, digest = _windows_wheel()
    original = (REPO / lock).read_text(encoding="utf-8")
    foreign = hashlib.sha256(b"not-the-published-wheel").hexdigest()
    assert foreign != digest and re.fullmatch(r"[0-9a-f]{64}", foreign)
    substituted = original.replace(digest, foreign)
    assert len(_lancedb_hashes(substituted)) == len(_lancedb_hashes(original))
    copy = tmp_path / Path(lock).name
    copy.write_text(substituted, encoding="utf-8")

    proc = _run("--lock", str(copy))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"is missing the publisher digest for {wheel}" in proc.stdout
    assert f"carries sha256:{foreign}, which matches no file the publisher lists" in proc.stdout


@pytest.mark.parametrize("lock", LOCKS)
def test_intact_copy_passes(lock, tmp_path):
    copy = tmp_path / Path(lock).name
    copy.write_text((REPO / lock).read_text(encoding="utf-8"), encoding="utf-8")
    proc = _run("--lock", str(copy))
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_version_move_without_snapshot_refresh_fails(tmp_path):
    text = (REPO / LOCKS[1]).read_text(encoding="utf-8")
    copy = tmp_path / "moved.txt"
    copy.write_text(re.sub(r"^lancedb==\S+", "lancedb==99.0.0", text, flags=re.MULTILINE), encoding="utf-8")
    proc = _run("--lock", str(copy))
    assert proc.returncode == 1
    assert "pins lancedb==99.0.0 but the publisher snapshot records" in proc.stdout
    assert "--refresh" in proc.stdout


@pytest.mark.parametrize(
    ("filename", "covered"),
    [
        ("lancedb-0.42.1-cp311-abi3-win_amd64.whl", True),
        ("lancedb-0.42.1-cp311-abi3-manylinux_2_28_x86_64.whl", True),
        ("lancedb-0.42.1-cp311-abi3-manylinux_2_28_aarch64.whl", True),
        ("lancedb-0.42.1-cp311-abi3-macosx_11_0_arm64.whl", True),
        ("numpy-2.4.6-cp311-cp311-macosx_10_9_x86_64.whl", True),
        ("pkg-1.0-cp39-abi3-win_amd64.whl", True),
        ("pkg-1.0-py2.py3-none-any.whl", True),
        ("numpy-2.4.6-cp312-cp312-win_amd64.whl", False),
        ("numpy-2.4.6-cp311-cp311-win32.whl", False),
        ("numpy-2.4.6-cp311-cp311-win_arm64.whl", False),
        ("numpy-2.4.6-cp311-cp311-musllinux_1_2_x86_64.whl", False),
        ("lancedb-0.42.1.tar.gz", False),
    ],
)
def test_covered_platform_classification(filename, covered):
    assert gate.covered_wheel(filename) is covered


def test_sdist_required_only_when_no_covered_wheel():
    assert gate.required_files({"p-1.tar.gz": "a" * 64}) == {"p-1.tar.gz": "a" * 64}
    files = {"p-1.tar.gz": "a" * 64, "p-1-py3-none-any.whl": "b" * 64}
    assert gate.required_files(files) == {"p-1-py3-none-any.whl": "b" * 64}


def _synthetic(tmp_path, hashes_for_native):
    native = {
        "nat-1.0-cp311-abi3-win_amd64.whl": "1" * 64,
        "nat-1.0-cp311-abi3-manylinux_2_28_x86_64.whl": "2" * 64,
        "nat-1.0-cp312-cp312-win_amd64.whl": "3" * 64,  # not CPython 3.11: optional
        "nat-1.0.tar.gz": "4" * 64,
    }
    pure = {"pure-2.0-py3-none-any.whl": "5" * 64, "pure-2.0.tar.gz": "6" * 64}
    lock = tmp_path / "lock.txt"
    lock.write_text(
        "nat==1.0 \\\n"
        + " \\\n".join(f"    --hash=sha256:{h}" for h in hashes_for_native)
        + "\n    # via -r spec\n"
        f"pure==2.0 \\\n    --hash=sha256:{'5' * 64} \\\n    --hash=sha256:{'6' * 64}\n",
        encoding="utf-8",
    )
    published = {("nat", "1.0"): native, ("pure", "2.0"): pure}
    return [("lock.txt", lock)], (lambda name, version: published[(name, version)])


def test_online_intact_passes(tmp_path):
    locks, fetch = _synthetic(tmp_path, ["1" * 64, "2" * 64, "4" * 64])
    assert gate.check_online(locks, {}, fetch=fetch) == []


def test_online_one_missing_hash_fails_naming_the_file(tmp_path):
    locks, fetch = _synthetic(tmp_path, ["2" * 64, "4" * 64])
    failures = gate.check_online(locks, {}, fetch=fetch)
    assert failures == [
        "FAIL: lock.txt nat==1.0 is missing the publisher digest for "
        f"nat-1.0-cp311-abi3-win_amd64.whl (sha256:{'1' * 64})"
    ]


def test_online_flags_snapshot_drift(tmp_path):
    locks, fetch = _synthetic(tmp_path, ["1" * 64, "2" * 64])
    stale = {"nat": {"version": "1.0", "files": {"nat-1.0-cp311-abi3-win_amd64.whl": "1" * 64}}}
    failures = gate.check_online(locks, stale, fetch=fetch)
    assert any("no longer equals the publisher's file list" in f for f in failures)


def _ci() -> dict:
    return yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def test_offline_gate_wired_into_quality_contracts():
    runs = [s.get("run", "").strip() for s in _ci()["jobs"]["quality-contracts"]["steps"]]
    assert "python scripts/check_p05_lock_wheel_digests.py" in runs


def test_online_gate_runs_in_the_verify_lockfiles_step():
    [step] = [
        s for s in _ci()["jobs"]["backend"]["steps"]
        if s.get("name", "").startswith("Verify lockfiles")
    ]
    lines = [ln.strip() for ln in step["run"].splitlines() if ln.strip()]
    assert step.get("working-directory") == "."
    assert lines[0] == "bash scripts/update-lock.sh"
    assert lines.index("python scripts/check_p05_lock_wheel_digests.py --online") > next(
        i for i, ln in enumerate(lines) if ln.startswith("git diff --exit-code")
    )


def test_online_unreachable_publisher_exits_2(monkeypatch, capsys):
    def _boom(name, version):
        raise gate.FetchError(f"https://pypi.org/pypi/{name}/{version}/json: offline")

    monkeypatch.setattr(gate, "fetch_files", _boom)
    assert gate.main(["--online"]) == 2
    out = capsys.readouterr().out
    assert out.startswith("FAIL: publisher metadata unreachable: https://pypi.org/pypi/")
