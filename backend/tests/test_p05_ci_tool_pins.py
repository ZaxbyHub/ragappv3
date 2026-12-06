"""Issue #801 AC3: every pip install in ci.yml installs ==-pinned requirements.

Drives ``scripts/check_p05_ci_tool_pins.py`` against the committed tree and
against minimal temp checkouts (``--root``) carrying the pre-fix range pins,
a bare inline package, a missing ``-r`` file and a nested ``-r`` range, and
cross-checks the gate's stdlib workflow reader against PyYAML.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_p05_ci_tool_pins.py"
WORKFLOW = Path(".github") / "workflows" / "ci.yml"

_spec = importlib.util.spec_from_file_location("check_p05_ci_tool_pins", SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

# backend/requirements-dev.txt as it stood before the #801 pins.
PRE_FIX_DEV = """ruff>=0.17.6,<1.0
pytest-cov>=7.1.0,<8.0
pytest-asyncio>=1.5.0,<2.0
requests>=2.31.0,<3.0
pytest-timeout>=2.4.0,<2.5
bandit>=1.9.4,<2.0
pytest-randomly>=5.1.0,<6.0
"""


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in (WORKFLOW, Path("backend/requirements-dev.txt"), Path("backend/requirements-lock-ci.txt")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / rel, root / rel)
    return root


def _run(root: Path | None = None) -> subprocess.CompletedProcess:
    args = [sys.executable, str(SCRIPT)] + (["--root", str(root)] if root else [])
    return subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=120)


def test_gate_green_on_current_tree():
    proc = _run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("OK: all ")


def test_pre_fix_range_pins_fail_first_on_ruff(tmp_path):
    root = _checkout(tmp_path)
    (root / "backend/requirements-dev.txt").write_text(PRE_FIX_DEV, encoding="utf-8")
    proc = _run(root)
    assert proc.returncode == 1
    first = proc.stdout.splitlines()[0]
    assert first.startswith("FAIL: ci.yml installs unpinned requirement ruff>=0.17.6,<1.0 "), first
    assert "via backend/requirements-dev.txt" in first
    for spec in ("bandit>=1.9.4,<2.0", "pytest-randomly>=5.1.0,<6.0"):
        assert f"unpinned requirement {spec} " in proc.stdout


def test_bare_inline_package_fails(tmp_path):
    root = _checkout(tmp_path)
    ci = root / WORKFLOW
    ci.write_text(ci.read_text(encoding="utf-8").replace("pytest-xdist==3.8.0", "pytest-xdist"), encoding="utf-8")
    proc = _run(root)
    assert proc.returncode == 1
    assert "FAIL: ci.yml installs unpinned requirement pytest-xdist (job 'backend' step 'Install dependencies')" in proc.stdout


def test_requirement_files_resolve_against_working_directory(tmp_path):
    root = _checkout(tmp_path)
    (root / "backend/requirements-dev.txt").unlink()
    proc = _run(root)
    assert proc.returncode == 1
    # Frontend venue + Backend jobs install it from working-directory backend/,
    # the SAST job from the repo root as backend/requirements-dev.txt: all three
    # resolve to the same missing file.
    assert "FAIL: ci.yml installs from missing requirements file backend/requirements-dev.txt" in proc.stdout


def test_nested_requirement_file_is_followed(tmp_path):
    root = _checkout(tmp_path)
    dev = root / "backend/requirements-dev.txt"
    dev.write_text(dev.read_text(encoding="utf-8") + "-r extra-tools.txt\n", encoding="utf-8")
    (root / "backend/extra-tools.txt").write_text("mypy~=1.0\n", encoding="utf-8")
    proc = _run(root)
    assert proc.returncode == 1
    assert "unpinned requirement mypy~=1.0 " in proc.stdout
    assert "via backend/extra-tools.txt" in proc.stdout


def test_pinned_requirement_shapes():
    assert gate._is_pinned("ruff==0.17.6")
    assert gate._is_pinned("uvicorn[standard]==0.40.0")
    assert gate._is_pinned("uvloop==0.21.0 ; sys_platform != 'win32'")
    for spec in ("ruff", "ruff>=0.17", "ruff==0.*", "ruff>=1,==1.2", "ruff~=0.17", "$TOOL==1.0"):
        assert not gate._is_pinned(spec), spec


def test_stdlib_reader_matches_pyyaml_on_ci_yml():
    text = (REPO / WORKFLOW).read_text(encoding="utf-8")
    ours = gate.load_workflow(text)["jobs"]
    ref = yaml.safe_load(text)["jobs"]
    assert list(ours) == list(ref)
    for job_id, job in ref.items():
        assert ((ours[job_id].get("defaults") or {}).get("run") or {}).get("working-directory") == (
            (job.get("defaults") or {}).get("run") or {}
        ).get("working-directory"), job_id
        assert len(ours[job_id]["steps"]) == len(job["steps"]), job_id
        for mine, theirs in zip(ours[job_id]["steps"], job["steps"]):
            for key in ("name", "run", "working-directory"):
                assert mine.get(key) == theirs.get(key), (job_id, key, theirs.get("name"))


def test_gate_wired_into_quality_contracts():
    ci = yaml.safe_load((REPO / WORKFLOW).read_text(encoding="utf-8"))
    runs = [s.get("run", "").strip() for s in ci["jobs"]["quality-contracts"]["steps"]]
    assert "python scripts/check_p05_ci_tool_pins.py" in runs


# ── reviewer follow-ups: fail-loud shapes, defaults, pip spellings ──────────

_MINI_HEAD = "name: CI\non:\n  push:\n    branches: [master]\n"


def _mini(tmp_path: Path, body: str, dev: str = "ruff>=1.0\n") -> Path:
    root = tmp_path / "mini"
    (root / WORKFLOW).parent.mkdir(parents=True)
    (root / WORKFLOW).write_text(_MINI_HEAD + body, encoding="utf-8")
    for sub in ("backend", "tools"):
        (root / sub).mkdir()
        (root / sub / "requirements-dev.txt").write_text(dev, encoding="utf-8")
    return root


def test_flow_style_step_item_fails_loud(tmp_path):
    root = _mini(tmp_path, "jobs:\n  a:\n    steps:\n      - {name: x, run: pip install ruff}\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert "is unreadable by this gate (flow-style value at jobs.a.steps[0]" in proc.stdout


def test_flow_style_step_list_fails_loud(tmp_path):
    root = _mini(tmp_path, "jobs:\n  a:\n    steps: [{run: pip install ruff}]\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert "flow-style value at jobs.a.steps" in proc.stdout


def test_flow_style_outside_jobs_is_tolerated(tmp_path):
    root = _mini(tmp_path, "jobs:\n  a:\n    steps:\n      - run: pip install ruff==1.0\n")
    proc = _run(root)
    assert proc.returncode == 0, proc.stdout


def test_workflow_level_defaults_working_directory_is_honoured(tmp_path):
    body = (
        "defaults:\n  run:\n    working-directory: tools\n"
        "jobs:\n  a:\n    steps:\n      - run: pip install -r requirements-dev.txt\n"
    )
    root = _mini(tmp_path, body)
    proc = _run(root)
    assert proc.returncode == 1
    assert "via tools/requirements-dev.txt" in proc.stdout


def test_job_defaults_override_workflow_defaults(tmp_path):
    body = (
        "defaults:\n  run:\n    working-directory: tools\n"
        "jobs:\n  a:\n    defaults:\n      run:\n        working-directory: backend\n"
        "    steps:\n      - run: pip install -r requirements-dev.txt\n"
    )
    root = _mini(tmp_path, body)
    proc = _run(root)
    assert "via backend/requirements-dev.txt" in proc.stdout


def test_expression_working_directory_fails_loud(tmp_path):
    body = (
        "jobs:\n  a:\n    defaults:\n      run:\n        working-directory: ${{ matrix.dir }}\n"
        "    steps:\n      - run: pip install ruff==1.0\n"
    )
    proc = _run(_mini(tmp_path, body))
    assert proc.returncode == 1
    assert "is not a literal path" in proc.stdout


def test_pip_spellings_are_all_matched():
    script = (
        "pip -q install a\n"
        "pip --disable-pip-version-check install b\n"
        "pip --cache-dir /tmp/c install c\n"
        "pip3.11 install d\n"
        "python -m pip --quiet install e\n"
        "uv pip install f\n"
        'bash -c "pip install g && echo ok"\n'
        "pip download h\n"
        "pip check\n"
    )
    assert [args for args in gate.pip_install_args(script)] == [
        ["a"], ["b"], ["c"], ["d"], ["e"], ["f"], ["g"],
    ]


def test_bash_c_unpinned_install_fails(tmp_path):
    body = "jobs:\n  a:\n    steps:\n      - run: bash -c \"pip -q install ruff\"\n"
    proc = _run(_mini(tmp_path, body))
    assert proc.returncode == 1
    assert "FAIL: ci.yml installs unpinned requirement ruff (job 'a'" in proc.stdout
