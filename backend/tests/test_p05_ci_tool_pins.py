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

import pytest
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
    # Every requirements file ci.yml installs from: the native-lock-install
    # job also installs the shipped lock (requirements-lock.txt).
    for rel in (
        WORKFLOW,
        Path("backend/requirements-dev.txt"),
        Path("backend/requirements-lock-ci.txt"),
        Path("backend/requirements-lock.txt"),
    ):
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
    # Frontend venue + Backend jobs install it as requirements-dev.txt from
    # working-directory backend/, the SAST job as backend/requirements-dev.txt
    # from the repo root. All three resolve to the same file, so the gate
    # reports it exactly once, attributed to the first install in workflow
    # order (the Frontend job).
    missing = [ln for ln in proc.stdout.splitlines() if "missing requirements file" in ln]
    assert missing == [
        "FAIL: ci.yml installs from missing requirements file backend/requirements-dev.txt "
        "(job 'frontend' step 'Frontend-toolchain contract nodes (#742 single-venue)')"
    ], proc.stdout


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


# ── review follow-ups (PR #1293): option spellings, drift guard, fail-loud ──


def _one_step(tmp_path: Path, run: str, dev: str = "ruff>=1.0\n") -> Path:
    return _mini(tmp_path, f"jobs:\n  a:\n    steps:\n      - run: {run}\n", dev)


def test_editable_installs_are_rejected(tmp_path):
    root = _one_step(tmp_path, "pip install -e . --editable=./tools -e./backend ruff==1.0")
    proc = _run(root)
    assert proc.returncode == 1
    assert proc.stdout.splitlines() == [
        f"FAIL: ci.yml installs unpinned requirement -e {spec} (job 'a' step '<unnamed>')"
        for spec in (".", "./tools", "./backend")
    ]


def test_editable_inside_a_requirement_file_is_rejected(tmp_path):
    root = _one_step(tmp_path, "pip install -r backend/requirements-dev.txt", dev="ruff==1.0\n-e ../tools\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert proc.stdout.splitlines() == [
        "FAIL: ci.yml installs unpinned requirement -e ../tools "
        "(job 'a' step '<unnamed>' via backend/requirements-dev.txt)"
    ]


@pytest.mark.parametrize(
    "spelling", ["-rbackend/requirements-dev.txt", "--requirement=backend/requirements-dev.txt"]
)
def test_attached_and_equals_requirement_forms_are_followed(tmp_path, spelling):
    proc = _run(_one_step(tmp_path, f"pip install {spelling}"))
    assert proc.returncode == 1
    assert proc.stdout.splitlines() == [
        "FAIL: ci.yml installs unpinned requirement ruff>=1.0 "
        "(job 'a' step '<unnamed>' via backend/requirements-dev.txt)"
    ]


def test_no_pip_install_is_reported_as_drift(tmp_path):
    proc = _run(_one_step(tmp_path, "echo nothing to install"))
    assert proc.returncode == 1
    assert proc.stdout == "FAIL: no pip install found in .github/workflows/ci.yml — parser or workflow drift\n"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("jobs:\n  a:\n    steps:\n      - run: &cmd pip install ruff==1.0\n", "anchors/aliases are not supported (line 8)"),
        ("x: &cmd pip install ruff==1.0\njobs:\n  a:\n    steps:\n      - run: *cmd\n", "anchors/aliases are not supported (line 5)"),
        ("jobs:\n  a:\n    steps:\n      - run: pip install\truff==1.0\n", "tab characters are not supported"),
    ],
)
def test_unsupported_yaml_shapes_fail_loud(tmp_path, body, reason):
    proc = _run(_mini(tmp_path, body))
    assert proc.returncode == 1
    assert proc.stdout == f"FAIL: .github/workflows/ci.yml is unreadable by this gate ({reason})\n"


def test_value_taking_general_options_and_mpip_are_matched():
    script = (
        "pip --local-log /tmp/l install a\n"
        "pip --resume-retries 3 install b\n"
        "pip --default-timeout 60 install c\n"
        "python -mpip install d\n"
        "python -mpip -q install e\n"
    )
    assert gate.pip_install_args(script) == [["a"], ["b"], ["c"], ["d"], ["e"]]


def test_general_value_options_match_pip():
    """The list is pip's own: every general option that takes a value."""
    pip_cmdoptions = pytest.importorskip("pip._internal.cli.cmdoptions")
    taking = {
        name
        for factory in pip_cmdoptions.general_group["options"]
        for option in [factory()]
        if option.takes_value()
        for name in option._short_opts + option._long_opts
    }
    assert taking <= gate._GLOBAL_VALUE_OPTIONS
    assert gate._GLOBAL_VALUE_OPTIONS <= gate._VALUE_OPTIONS


def test_value_options_after_install_are_skipped(tmp_path):
    root = _one_step(tmp_path, "pip install --local-log l.txt --resume-retries 3 ruff==1.0")
    proc = _run(root)
    assert proc.returncode == 0, proc.stdout


def test_missing_workflow_fails_without_traceback(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    proc = _run(empty)
    assert proc.returncode == 1
    assert proc.stderr == ""
    assert proc.stdout == (
        f"FAIL: .github/workflows/ci.yml is unreadable by this gate ({empty / WORKFLOW} does not exist)\n"
    )


def test_undecodable_workflow_fails_without_traceback(tmp_path):
    root = _one_step(tmp_path, "pip install ruff==1.0")
    (root / WORKFLOW).write_bytes(b"name: CI\n\xff\xfe\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert proc.stderr == ""
    [line] = proc.stdout.splitlines()
    assert line.startswith("FAIL: .github/workflows/ci.yml is unreadable by this gate (")
    assert "cannot be read" in line


def test_undecodable_requirement_file_fails_without_traceback(tmp_path):
    root = _one_step(tmp_path, "pip install -r backend/requirements-dev.txt")
    (root / "backend" / "requirements-dev.txt").write_bytes(b"ruff==1.0\n\xff\xfe\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert proc.stderr == ""
    [line] = proc.stdout.splitlines()
    assert line.startswith(
        "FAIL: ci.yml installs from unreadable requirements file backend/requirements-dev.txt (job 'a' step '<unnamed>': "
    ), line


# ── review follow-ups, round 2 (PR #1293 cubic) ─────────────────────────────


def _install_value_options() -> set[str]:
    install = pytest.importorskip("pip._internal.commands.install")
    command = install.InstallCommand("install", "summary")
    return {
        name
        for option in command.parser._get_all_options()
        if option.takes_value()
        for name in option._short_opts + option._long_opts
    }


def test_install_value_options_match_pip():
    """Every value-taking ``pip install`` option of the installed pip is known."""
    assert _install_value_options() <= gate._VALUE_OPTIONS


def test_install_value_options_after_install_are_skipped(tmp_path):
    run = (
        "pip install --src d --abi cp311 --implementation cp --global-option x -C k=v "
        "--config-settings k=v --root-user-action ignore --pypi-url u ruff==1.0"
    )
    proc = _run(_one_step(tmp_path, run))
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize(
    ("args", "shown"),
    [("--group dev", "--group dev"), ("--group=dev", "--group dev"),
     ("--requirements-from-script tool.py", "--requirements-from-script tool.py")],
)
def test_group_and_script_requirements_fail_as_unprovable(tmp_path, args, shown):
    proc = _run(_one_step(tmp_path, f"pip install {args} ruff==1.0"))
    assert proc.returncode == 1
    assert proc.stdout == f"FAIL: ci.yml installs unpinned requirement {shown} (job 'a' step '<unnamed>')\n"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("jobs: foo\n", "jobs is not a block mapping ('foo')"),
        ("jobs:\n  a: foo\n", "job 'a' is not a block mapping"),
        ("jobs:\n  a:\n    steps: foo\n", "job 'a' steps is not a block sequence"),
        ("jobs:\n  a:\n    steps:\n      run: pip install ruff\n", "job 'a' steps is not a block sequence"),
        ("jobs:\n  a:\n    steps:\n      - pip install ruff\n", "job 'a' steps[0] is not a block mapping"),
        ("jobs:\n  a:\n    steps:\n      - run:\n          x: pip install ruff\n", "job 'a' steps[0] run is not a string"),
        (
            "jobs:\n  a:\n    steps:\n      - run: pip install ruff==1.0\n        working-directory:\n          x: y\n",
            "job 'a' steps[0] working-directory is not a string",
        ),
    ],
)
def test_wrong_workflow_shapes_fail_loud_without_traceback(tmp_path, body, reason):
    proc = _run(_mini(tmp_path, body))
    assert proc.returncode == 1
    assert proc.stderr == ""
    assert proc.stdout == f"FAIL: .github/workflows/ci.yml is unreadable by this gate ({reason})\n"
