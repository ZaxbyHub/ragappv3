"""Issue #801: the locks must install cleanly on the promised non-Linux OSes.

``docs/engineering/lockfiles.md`` and ``backend/README.md`` promise that both
hash-pinned locks install on Windows x64 and macOS, but every other CI job
installs them on Linux only. These structural tests pin the
``native-lock-install`` job in ``.github/workflows/ci.yml``: a Windows +
macOS matrix, a fresh venv per documented lock, ``--require-hashes``,
``pip check`` after each install, a native ``lancedb`` import smoke, the
wheel-source check (``scripts/p05_wheel_sources.py``, executed here against
sample ``pip --report`` files), a bounded timeout, and a paths filter that
arms the job whenever a lock, an update script, the check (or the job
itself) changes.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
CI = REPO / ".github" / "workflows" / "ci.yml"
JOB = "native-lock-install"
LOCKS = ("backend/requirements-lock.txt", "backend/requirements-lock-ci.txt")
WHEEL_SOURCES = REPO / "scripts" / "p05_wheel_sources.py"


def _workflow() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _job() -> dict:
    jobs = _workflow()["jobs"]
    assert JOB in jobs, f"ci.yml has no {JOB} job (issue #801 per-OS lock install)"
    return jobs[JOB]


def _run_scripts(job: dict) -> list[str]:
    return [step["run"] for step in job["steps"] if isinstance(step, dict) and step.get("run")]


def test_job_runs_on_windows_and_macos_matrix():
    job = _job()
    matrix = job["strategy"]["matrix"]
    oses = {entry["os"] for entry in matrix.get("include", [])} | set(matrix.get("os", []))
    assert {"windows-latest", "macos-latest"} <= oses, oses
    assert job["runs-on"] == "${{ matrix.os }}"
    assert job["strategy"].get("fail-fast") is False, "one OS failing must not hide the other"
    assert isinstance(job.get("timeout-minutes"), int) and 0 < job["timeout-minutes"] <= 60


def test_each_documented_lock_installs_with_require_hashes_then_pip_check():
    scripts = _run_scripts(_job())
    for lock in LOCKS:
        installs = [
            s for s in scripts
            if re.search(rf"pip install\b[^\n]*--require-hashes[^\n]*-r {re.escape(lock)}(\s|$)", s)
        ]
        assert len(installs) == 1, f"exactly one --require-hashes install of {lock}: {installs}"
        script = installs[0]
        lines = script.splitlines()
        venv = [ln for ln in lines if re.match(r"python -m venv \S+$", ln.strip())]
        assert venv, f"{lock} must install into a fresh venv: {script}"
        install_at = next(i for i, ln in enumerate(lines) if f"-r {lock}" in ln)
        assert any("pip check" in ln for ln in lines[install_at + 1:]), (
            f"pip check must follow the {lock} install: {script}"
        )
    assert not any("--only-binary" in s for s in scripts), (
        "the installs mirror the documented recipes (no --only-binary)"
    )


def test_native_import_smoke_and_wheel_only_check():
    scripts = "\n".join(_run_scripts(_job()))
    assert "import tempfile, lancedb, pyarrow" in scripts
    assert "for venv in venv-lock-ci venv-lock" in scripts, "the smoke must cover both venvs"
    assert "python scripts/p05_wheel_sources.py pip-report-lock-ci.json pip-report-lock.json" in [
        s.strip() for s in _run_scripts(_job())
    ], "the sdist allowlist step must run the wheel-source check on both install reports"


def _report(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"install": [
        {"metadata": {"name": pkg, "version": "1.0"},
         "download_info": {"url": f"https://files.pythonhosted.org/packages/ab/cd/{filename}"}}
        for pkg, filename in files.items()
    ]}), encoding="utf-8")
    return path


def _wheel_sources(*reports: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(WHEEL_SOURCES), *map(str, reports)],
        cwd=REPO, capture_output=True, text=True, timeout=60,
    )


def test_wheel_source_check_passes_wheels_and_the_sdist_only_allowlist(tmp_path):
    ci = _report(tmp_path, "ci.json", {"lancedb": "lancedb-1.0-cp39-abi3-win_amd64.whl"})
    shipped = _report(tmp_path, "lock.json", {
        "pyarrow": "pyarrow-1.0-cp311-cp311-macosx_12_0_arm64.whl",
        "LangDetect": "langdetect-1.0.tar.gz",  # the allowlist ignores name case
    })
    proc = _wheel_sources(ci, shipped)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout == "OK: every locked package installed from a wheel (sdist-only allowlist: ['langdetect'] )\n"


@pytest.mark.parametrize("sdist", ["lancedb-1.0.tar.gz", "lancedb-1.0.zip"])
def test_wheel_source_check_fails_on_an_sdist_install(tmp_path, sdist):
    ok = _report(tmp_path, "ci.json", {"pyarrow": "pyarrow-1.0-cp311-cp311-win_amd64.whl"})
    bad = _report(tmp_path, "lock.json", {"LanceDB": sdist, "langdetect": "langdetect-1.0.tar.gz"})
    proc = _wheel_sources(ok, bad)
    assert proc.returncode == 1
    assert proc.stdout == f"{bad}: LanceDB==1.0 installed from {sdist}\n"
    assert proc.stderr == "FAIL: a locked package installed from an sdist instead of a wheel\n"


def test_wheel_source_check_without_reports_fails():
    proc = _wheel_sources()
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr.startswith("usage: python scripts/p05_wheel_sources.py")


def test_job_is_armed_by_the_lock_paths_filter():
    workflow = _workflow()
    job = workflow["jobs"][JOB]
    assert job["needs"] == "changes"
    assert job["if"] == "needs.changes.outputs.native_lock == 'true'"
    changes = workflow["jobs"]["changes"]
    assert changes["outputs"]["native_lock"] == "${{ steps.filter.outputs.native_lock }}"
    filter_step = next(s for s in changes["steps"] if s.get("id") == "filter")
    patterns = yaml.safe_load(filter_step["with"]["filters"])["native_lock"]
    for path in (*LOCKS, "backend/requirements.txt", "backend/requirements-ci.txt",
                 "scripts/update-lock.sh", "scripts/update-lock.ps1",
                 "scripts/p05_wheel_sources.py", ".github/workflows/ci.yml"):
        assert any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns), (
            f"{path} must arm the native lock install: {patterns}"
        )
