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
        # abi3 is forward-compatible only: a cp312-abi3 wheel needs >= 3.12
        ("pkg-1.0-cp312-abi3-win_amd64.whl", False),
        ("pkg-1.0-py2.py3-none-any.whl", True),
        ("pkg-1.0-py311-none-any.whl", True),
        ("pkg-1.0-py312-none-any.whl", False),
        ("pkg-1.0-cp311-cp311-macosx_10_9_universal2.whl", True),
        ("pkg-1.0-cp311-cp311-macosx_10_9_intel.whl", True),
        ("pkg-1.0-cp311-cp311-macosx_10_9_i386.whl", False),
        ("numpy-2.4.6-cp312-cp312-win_amd64.whl", False),
        ("numpy-2.4.6-cp311-cp311-win32.whl", False),
        ("numpy-2.4.6-cp311-cp311-win_arm64.whl", False),
        ("numpy-2.4.6-cp311-cp311-musllinux_1_2_x86_64.whl", False),
        # generic tags pip installs on a manylinux host (PyPI rejects new uploads)
        ("pkg-1.0-cp311-cp311-linux_x86_64.whl", True),
        ("pkg-1.0-cp311-cp311-linux_aarch64.whl", True),
        ("pkg-1.0-cp311-cp311-linux_i686.whl", False),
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


# ── review follow-ups (PR #1293): parsing, refresh, fail-loud inputs, --root ─


def test_normalize_folds_case_and_separators():
    assert gate.normalize("Lance_DB") == "lance-db"
    assert gate.normalize("zope.interface") == "zope-interface"
    assert gate.normalize("A--b__C") == "a-b-c"


def test_offline_matches_a_non_normalized_lock_name(tmp_path):
    text = (REPO / LOCKS[1]).read_text(encoding="utf-8")
    copy = tmp_path / "spelled.txt"
    copy.write_text(re.sub(r"^lancedb==", "LanceDB==", text, flags=re.MULTILINE), encoding="utf-8")
    snapshot = gate.load_snapshot(SNAPSHOT)
    assert gate.check_offline([("spelled.txt", copy)], snapshot) == []


@pytest.mark.parametrize("lock", LOCKS)
def test_extras_entries_are_parsed(lock):
    entries, uncheckable = gate.parse_lock(REPO / lock)
    assert uncheckable == []
    pins = {name: version for name, version, _ in entries}
    assert "uvicorn" in pins and "passlib" in pins, lock
    [(_, _, passlib_hashes)] = [e for e in entries if e[0] == "passlib"]
    assert passlib_hashes, "passlib[argon2, bcrypt] entry lost its hashes"


def test_uncheckable_lock_line_fails_offline_and_online(tmp_path):
    lock = tmp_path / "lock.txt"
    original = (REPO / LOCKS[1]).read_text(encoding="utf-8")
    lock.write_text(original + "some-package>=1.0 \\\n    --hash=sha256:" + "0" * 64 + "\n", encoding="utf-8")
    expected = f"FAIL: {lock} has an entry the gate cannot check: some-package>=1.0 --hash=sha256:{'0' * 64}"

    proc = _run("--lock", str(lock))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stdout.splitlines() == [expected]

    published = {}
    for name, version, hashes in gate.parse_lock(REPO / LOCKS[1])[0]:
        # sdist-named files: a listing with no covered wheel and no sdist fails closed
        published[(name, version)] = {f"{name}-{version}-{h[:8]}.tar.gz": h for h in hashes}
    failures = gate.check_online([(str(lock), lock)], {}, fetch=lambda n, v: published[(n, v)])
    assert failures == [expected]


def test_real_locks_have_no_uncheckable_lines():
    for lock in LOCKS:
        entries, uncheckable = gate.parse_lock(REPO / lock)
        assert uncheckable == [] and len(entries) > 20, lock


def _snapshot_root(tmp_path, lancedb_pins):
    root = tmp_path / "root"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "p05_lock_wheel_digests.json").write_text(
        json.dumps({"_comment": "kept", "packages": {"lancedb": {"version": "0", "files": {}}}}),
        encoding="utf-8",
    )
    locks = []
    for i, version in enumerate(lancedb_pins):
        lock = root / f"lock{i}.txt"
        lock.write_text(f"lancedb=={version} \\\n    --hash=sha256:{'a' * 64}\n", encoding="utf-8")
        locks.append((lock.name, lock))
    return root, locks


def test_refresh_rewrites_the_snapshot_from_the_fetched_listing(tmp_path):
    root, locks = _snapshot_root(tmp_path, ["1.2.3", "1.2.3"])
    calls = []

    def fake(name, version):
        calls.append((name, version))
        return {"lancedb-1.2.3.tar.gz": "B" * 64, "lancedb-1.2.3-cp311-abi3-win_amd64.whl": "c" * 64}

    path = root / "scripts" / "p05_lock_wheel_digests.json"
    assert gate.refresh(locks, path, fetch=fake) == []
    assert calls == [("lancedb", "1.2.3")]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["_comment"] == "kept"
    assert data["packages"]["lancedb"] == {
        "version": "1.2.3",
        "files": {"lancedb-1.2.3-cp311-abi3-win_amd64.whl": "c" * 64, "lancedb-1.2.3.tar.gz": "B" * 64},
    }


def test_refresh_refuses_two_pinned_versions(tmp_path):
    root, locks = _snapshot_root(tmp_path, ["1.2.3", "1.2.4"])
    path = root / "scripts" / "p05_lock_wheel_digests.json"
    before = path.read_text(encoding="utf-8")
    failures = gate.refresh(locks, path, fetch=lambda n, v: pytest.fail("must not fetch"))
    assert failures == ["FAIL: the locks pin lancedb at ['1.2.3', '1.2.4']; expected exactly one"]
    assert path.read_text(encoding="utf-8") == before


def test_root_governs_snapshot_refresh_and_relative_locks(tmp_path, monkeypatch, capsys):
    root, _ = _snapshot_root(tmp_path, ["1.2.3"])
    monkeypatch.setattr(gate, "fetch_files", lambda n, v: {"lancedb-1.2.3.tar.gz": "a" * 64})
    assert gate.main(["--refresh", "--root", str(root), "--lock", "lock0.txt"]) == 0
    assert capsys.readouterr().out == "OK: refreshed scripts/p05_lock_wheel_digests.json from PyPI\n"
    snapshot = json.loads((root / "scripts" / "p05_lock_wheel_digests.json").read_text(encoding="utf-8"))
    assert snapshot["packages"]["lancedb"]["version"] == "1.2.3"
    # the committed snapshot is untouched, and the offline check reads root's
    assert json.loads(SNAPSHOT.read_text(encoding="utf-8"))["packages"]["lancedb"]["version"] != "1.2.3"
    assert gate.main(["--root", str(root), "--lock", "lock0.txt"]) == 0
    assert capsys.readouterr().out.startswith("OK: lancedb digests in lock0.txt match")


def test_root_default_locks_resolve_under_root(tmp_path):
    root = tmp_path / "root"
    for rel in (*LOCKS, "scripts/p05_lock_wheel_digests.json"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes((REPO / rel).read_bytes())
    wheel, digest = _windows_wheel()
    ci_lock = root / LOCKS[1]
    ci_lock.write_text(ci_lock.read_text(encoding="utf-8").replace(digest, "f" * 64), encoding="utf-8")
    proc = _run("--root", str(root))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"FAIL: {LOCKS[1]} lancedb==" in proc.stdout and wheel in proc.stdout
    assert LOCKS[0] not in proc.stdout


def test_online_checks_snapshot_version_absent_from_the_locks(tmp_path):
    locks, fetch = _synthetic(tmp_path, ["1" * 64, "2" * 64, "4" * 64])
    calls = []

    def tracking(name, version):
        calls.append((name, version))
        if (name, version) == ("other", "0.9"):
            return {"other-0.9.tar.gz": "9" * 64}
        return fetch(name, version)

    stale = {"other": {"version": "0.9", "files": {"other-0.9.tar.gz": "8" * 64}}}
    failures = gate.check_online(locks, stale, fetch=tracking)
    assert ("other", "0.9") in calls
    assert failures == [
        "FAIL: scripts/p05_lock_wheel_digests.json other==0.9 no longer equals the "
        "publisher's file list; run --refresh and review the diff"
    ]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--lock", "/nonexistent/lock.txt"], "FAIL: lock /nonexistent/lock.txt does not exist"),
        (["--root", "{empty}"], "FAIL: publisher snapshot {empty}/scripts/p05_lock_wheel_digests.json does not exist"),
        (["--root", "{nosnap}"], "FAIL: publisher snapshot {nosnap}/scripts/p05_lock_wheel_digests.json does not exist"),
        (["--root", "{badjson}"], "FAIL: publisher snapshot {badjson}/scripts/p05_lock_wheel_digests.json is not valid JSON"),
        (["--root", "{badshape}"], "FAIL: publisher snapshot {badshape}/scripts/p05_lock_wheel_digests.json has no packages"),
        (["--root", "{baddigest}"], "FAIL: publisher snapshot {baddigest}/scripts/p05_lock_wheel_digests.json lancedb file 'x.whl' has digest 5,"),
        (["--root", "{strdigest}"], "FAIL: publisher snapshot {strdigest}/scripts/p05_lock_wheel_digests.json lancedb file 'x.whl' has digest 'abc',"),
        (["--root", "{nolock}"], "FAIL: lock {nolock}/backend/requirements-lock.txt does not exist"),
        (["--lock", "{binlock}"], "FAIL: lock {binlock} is unreadable"),
    ],
)
@pytest.mark.parametrize("mode", [[], ["--online"], ["--refresh"]])
def test_missing_or_malformed_inputs_fail_without_traceback(tmp_path, args, expected, mode):
    dirs = {name: tmp_path / name for name in ("empty", "nosnap", "badjson", "badshape", "nolock", "baddigest", "strdigest")}
    for d in dirs.values():
        d.mkdir()
    for name, body in (
        ("badjson", "{not json"),
        ("badshape", '{"packages": {"lancedb": {"version": "1"}}}'),
        ("baddigest", '{"packages": {"lancedb": {"version": "1", "files": {"x.whl": 5}}}}'),
        ("strdigest", '{"packages": {"lancedb": {"version": "1", "files": {"x.whl": "abc"}}}}'),
    ):
        (dirs[name] / "scripts").mkdir()
        (dirs[name] / "scripts" / "p05_lock_wheel_digests.json").write_text(body, encoding="utf-8")
    (dirs["nosnap"] / "backend").mkdir()
    (dirs["nolock"] / "scripts").mkdir()
    (dirs["nolock"] / "scripts" / "p05_lock_wheel_digests.json").write_bytes(SNAPSHOT.read_bytes())
    binlock = tmp_path / "bin-lock.txt"
    binlock.write_bytes(b"lancedb==0.42.1 \xff\xfe\n")
    fmt = {**{k: str(v) for k, v in dirs.items()}, "binlock": str(binlock)}
    proc = _run(*mode, *[a.format(**fmt) for a in args])
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stderr == ""
    [line] = proc.stdout.splitlines()
    # The gate prints OS-native paths (Windows renders backslashes and a
    # drive-relative "/x" becomes "C:/x" after normalization); compare after
    # stripping both so the assertion is host-independent.
    import re as _re
    def _norm(s: str) -> str:
        # Strip a drive prefix wherever a path starts (also mid-message,
        # after "FAIL: lock " etc.), so a POSIX literal like /nonexistent
        # compares equal to its C:\nonexistent rendering.
        return _re.sub(r"(^|[\s(])[A-Za-z]:", r"\1", s.replace("\\", "/"))
    assert _norm(line).startswith(_norm(expected.format(**fmt))), line


def test_incomplete_read_is_retried_then_reported_unreachable(monkeypatch, capsys):
    import http.client

    calls = []

    def incomplete(url, timeout):
        calls.append(url)
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(gate.urllib.request, "urlopen", incomplete)
    monkeypatch.setattr(gate.time, "sleep", lambda seconds: None)
    with pytest.raises(gate.FetchError):
        gate.fetch_files("lancedb", "0.42.1")
    assert len(calls) == gate.FETCH_ATTEMPTS

    calls.clear()
    assert gate.main(["--online"]) == 2
    out = capsys.readouterr().out
    assert out.startswith("FAIL: publisher metadata unreachable: https://pypi.org/pypi/")
    assert "IncompleteRead" in out


def test_online_success_message_states_both_contracts(monkeypatch, capsys):
    snapshot = gate.load_snapshot(SNAPSHOT)
    listings = {}
    for lock in LOCKS:
        for name, version, hashes in gate.parse_lock(REPO / lock)[0]:
            listings.setdefault((name, version), {}).update({f"{name}-{version}-{h[:8]}.tar.gz": h for h in hashes})
    for name, record in snapshot.items():
        listings[(gate.normalize(name), record["version"])] = record["files"]
    monkeypatch.setattr(gate, "fetch_files", lambda n, v: listings[(n, v)])
    assert gate.main(["--online"]) == 0
    assert capsys.readouterr().out == (
        f"OK: every entry of {', '.join(LOCKS)} carries every covered-platform publisher digest "
        "and only digests the publisher lists (live PyPI)\n"
    )


# ── review follow-ups, round 2 (PR #1293 cubic) ─────────────────────────────


@pytest.mark.parametrize("packages", [{}, {"other": {"version": "1", "files": {}}}])
@pytest.mark.parametrize("mode", [[], ["--online"]])
def test_snapshot_without_a_lancedb_record_fails(tmp_path, packages, mode):
    """An empty packages mapping must not let the offline gate check nothing."""
    root = tmp_path / "root"
    (root / "scripts").mkdir(parents=True)
    path = root / "scripts" / "p05_lock_wheel_digests.json"
    path.write_text(json.dumps({"packages": packages}), encoding="utf-8")
    proc = _run(*mode, "--root", str(root), "--lock", str(REPO / LOCKS[1]))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stderr == ""
    assert proc.stdout == (
        f"FAIL: publisher snapshot {path} has no record for lancedb; "
        "run `python scripts/check_p05_lock_wheel_digests.py --refresh`\n"
    )


_H = "5" * 64


@pytest.mark.parametrize(
    "line",
    [
        f"pure==2.0 garbage --hash=sha256:{_H}",
        f"pure==2.0junk --hash=sha256:{_H}",
        f"pure==2.0 --hash=sha256:{_H} trailing",
        f"pure==2.0 --index-url https://example.invalid --hash=sha256:{_H}",
        f"pure==2.0 --hash=sha256:{_H} --hash=sha512:{'f' * 128}",
        f"pure==2.0 --hash=sha384:{'f' * 96}",
        f"pure==2.0 --hash=md5:{'f' * 32}",
        "pure==2.0 --hash=sha256:abc",
        f"pure==2.0 --HASH=sha256:{_H}",
        f"pure==2.0 --hash=SHA256:{_H}",
        f"pure==2.0 ; extra == 'a -b' --hash=sha256:{_H}",
    ],
)
def test_entry_with_anything_but_pin_marker_and_sha256_hashes_is_uncheckable(tmp_path, line):
    lock = tmp_path / "lock.txt"
    lock.write_text(line.replace(" --", " \\\n    --") + "\n", encoding="utf-8")
    entries, uncheckable = gate.parse_lock(lock)
    assert entries == []
    assert uncheckable == [line]


@pytest.mark.parametrize(
    ("line", "version"),
    [
        (f"pure==2.0 ; python_full_version < '3.12' --hash=sha256:{_H}", "2.0"),
        (f"pure[x, y]==2.0rc1.post2.dev3+local.1 --hash sha256:{_H}  # pinned", "2.0rc1.post2.dev3+local.1"),
        (f"pure==2.0 ; sys_platform == 'win32' or sys_platform == 'emscripten' --hash=sha256:{_H}", "2.0"),
        (f"pure==2.0RC1 ; platform_version == 'a#b' --hash=sha256:{_H}", "2.0RC1"),
    ],
)
def test_entry_with_marker_comment_and_sha256_hashes_parses(tmp_path, line, version):
    lock = tmp_path / "lock.txt"
    lock.write_text(line.replace(" --", " \\\n    --") + "\n", encoding="utf-8")
    assert gate.parse_lock(lock) == ([("pure", version, {_H})], [])


def test_sha512_hash_beside_the_publisher_digest_fails_online(tmp_path):
    """pip accepts any listed algorithm, so an unchecked sha512 could admit a foreign file."""
    lock = tmp_path / "lock.txt"
    lock.write_text(f"pure==2.0 \\\n    --hash=sha256:{_H} \\\n    --hash=sha512:{'f' * 128}\n", encoding="utf-8")
    failures = gate.check_online([("lock.txt", lock)], {}, fetch=lambda n, v: {"pure-2.0-py3-none-any.whl": _H})
    assert failures == [
        f"FAIL: lock.txt has an entry the gate cannot check: pure==2.0 --hash=sha256:{_H} --hash=sha512:{'f' * 128}"
    ]


@pytest.mark.parametrize("hashes", [[], ["7" * 64]])
def test_release_with_no_covered_wheel_and_no_sdist_fails_closed(tmp_path, hashes):
    lock = tmp_path / "lock.txt"
    lock.write_text("odd==1.0" + "".join(f" \\\n    --hash=sha256:{h}" for h in hashes) + "\n", encoding="utf-8")
    listing = {"odd-1.0-cp311-cp311-musllinux_1_2_x86_64.whl": "7" * 64}
    failures = gate.check_online([("lock.txt", lock)], {}, fetch=lambda n, v: listing)
    assert failures == [
        "FAIL: lock.txt odd==1.0: the publisher lists no covered-platform wheel and no sdist, "
        "so no digest proves the entry installable"
    ]
