"""Issue #801: the locks must install cleanly on the promised non-Linux OSes.

``docs/engineering/lockfiles.md`` and ``backend/README.md`` promise that both
hash-pinned locks install on Windows x64 and macOS, but every other CI job
installs them on Linux only. These structural tests pin the
``native-lock-install`` job in ``.github/workflows/ci.yml``: a Windows +
macOS matrix, a fresh venv per documented lock, ``--require-hashes``,
``pip check`` after each install, a native ``lancedb`` import smoke, a
bounded timeout, and a paths filter that arms the job whenever a lock (or
the job itself) changes.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CI = REPO / ".github" / "workflows" / "ci.yml"
JOB = "native-lock-install"
LOCKS = ("backend/requirements-lock.txt", "backend/requirements-lock-ci.txt")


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
    assert "pip-report-lock-ci.json pip-report-lock.json" in scripts, (
        "the sdist allowlist step must read both install reports"
    )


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
                 "scripts/update-lock.sh", ".github/workflows/ci.yml"):
        assert any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns), (
            f"{path} must arm the native lock install: {patterns}"
        )
