"""Issue #801 AC4: documented recipes never mix hashed and unhashed requirements.

Drives ``scripts/check_p05_install_recipes.py`` against the committed docs
and against temp copies (``--root``) carrying the pre-fix README recipe, a
mixed lockfiles.md recipe, and an inline package after a hashed lock.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_p05_install_recipes.py"
README = "backend/README.md"
LOCKFILES = "docs/engineering/lockfiles.md"
INSTALL = "INSTALLATION.md"
PRE_FIX = "pip install -r backend/requirements-lock-ci.txt -r backend/requirements-dev.txt"


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in (README, LOCKFILES, INSTALL):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / rel, root / rel)
    return root


def _append(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def _run(root: Path | None = None) -> subprocess.CompletedProcess:
    args = [sys.executable, str(SCRIPT)] + (["--root", str(root)] if root else [])
    return subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=60)


def test_gate_green_on_current_docs():
    proc = _run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert PRE_FIX not in (REPO / README).read_text(encoding="utf-8")


def test_pre_fix_readme_recipe_fails(tmp_path):
    root = _checkout(tmp_path)
    _append(root, README, f"\n```\n{PRE_FIX}\n```\n")
    _append(root, LOCKFILES, f"\n```\n{PRE_FIX}\n```\n")
    proc = _run(root)
    assert proc.returncode == 1
    lines = proc.stdout.splitlines()
    assert lines[0].startswith(
        "FAIL: backend/README.md mixes hashed and unhashed requirement files in one pip install"
    ), lines[0]
    assert lines[1].startswith(
        "FAIL: docs/engineering/lockfiles.md mixes hashed and unhashed requirement files in one pip install"
    ), lines[1]


def test_inline_mixed_recipe_with_continuation_fails(tmp_path):
    root = _checkout(tmp_path)
    _append(root, LOCKFILES, "\n```bash\npip install --require-hashes \\\n    -r requirements-lock.txt pytest-xdist\n```\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert "FAIL: docs/engineering/lockfiles.md mixes hashed" in proc.stdout


def test_separate_commands_pass(tmp_path):
    root = _checkout(tmp_path)
    _append(
        root,
        README,
        "\n`pip install --require-hashes -r backend/requirements-lock.txt` then "
        "`pip install -r backend/requirements-dev.txt`\n",
    )
    proc = _run(root)
    assert proc.returncode == 0, proc.stdout


def test_gate_wired_into_quality_contracts():
    ci = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    runs = [s.get("run", "").strip() for s in ci["jobs"]["quality-contracts"]["steps"]]
    assert "python scripts/check_p05_install_recipes.py" in runs


def test_option_between_pip_and_install_and_bash_c_are_matched(tmp_path):
    root = _checkout(tmp_path)
    _append(root, README, '\n```\nbash -c "python -m pip -q install -r backend/requirements-lock.txt -r backend/requirements-dev.txt"\n```\n')
    proc = _run(root)
    assert proc.returncode == 1
    assert "FAIL: backend/README.md mixes hashed" in proc.stdout


def test_windows_paths_are_normalized(tmp_path):
    root = _checkout(tmp_path)
    _append(root, README, "\n```powershell\npip3.11 install -r backend\\requirements-lock-ci.txt -r backend\\requirements-dev.txt\n```\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert "-r backend/requirements-lock-ci.txt -r backend/requirements-dev.txt" in proc.stdout


# ── review follow-ups (PR #1293): lock spellings, value skip, fail-loud ─────


@pytest.mark.parametrize(
    "lock_arg", ["--requirement=backend/requirements-lock.txt", "-rbackend/requirements-lock.txt"]
)
def test_equals_and_attached_lock_forms_are_hashed(tmp_path, lock_arg):
    root = _checkout(tmp_path)
    _append(root, README, f"\n```\npip install {lock_arg} -r backend/requirements-dev.txt\n```\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert "FAIL: backend/README.md mixes hashed" in proc.stdout
    assert f": pip install {lock_arg} -r backend/requirements-dev.txt)" in proc.stdout


@pytest.mark.parametrize(
    "lock_arg", ["--requirement=backend/requirements-lock.txt", "-rbackend/requirements-lock.txt"]
)
def test_equals_and_attached_lock_forms_alone_pass(tmp_path, lock_arg):
    root = _checkout(tmp_path)
    _append(root, README, f"\n```\npip install --require-hashes {lock_arg}\n```\n")
    proc = _run(root)
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize(
    "recipe",
    [
        "pip install --require-hashes -c constraints.txt -r backend/requirements-lock.txt",
        "pip install --require-hashes -i https://pypi.org/simple -r backend/requirements-lock.txt",
        "pip install --local-log l.txt --resume-retries 3 -r backend/requirements-lock.txt",
        "pip --local-log l.txt --resume-retries 3 --default-timeout 60 install -r backend/requirements-lock.txt",
    ],
)
def test_option_values_are_not_counted_as_requirements(tmp_path, recipe):
    root = _checkout(tmp_path)
    _append(root, README, f"\n```\n{recipe}\n```\n")
    proc = _run(root)
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize(
    "recipe",
    [
        "pip --local-log l.txt install -r backend/requirements-lock.txt ruff",
        "pip --resume-retries 3 install -r backend/requirements-lock.txt ruff",
        "pip --default-timeout 60 install -r backend/requirements-lock.txt ruff",
        "python -mpip install -r backend/requirements-lock.txt ruff",
    ],
)
def test_general_value_options_and_mpip_reach_the_install(tmp_path, recipe):
    root = _checkout(tmp_path)
    _append(root, README, f"\n```\n{recipe}\n```\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert "FAIL: backend/README.md mixes hashed" in proc.stdout


def test_undecodable_doc_fails_without_traceback(tmp_path):
    root = _checkout(tmp_path)
    (root / README).write_bytes(b"# README\n\xff\xfe\n")
    proc = _run(root)
    assert proc.returncode == 1
    assert proc.stderr == ""
    [line] = proc.stdout.splitlines()
    assert line.startswith("FAIL: backend/README.md is unreadable ("), line


def test_missing_root_fails_once_per_doc(tmp_path):
    proc = _run(tmp_path / "nowhere")
    assert proc.returncode == 1
    assert proc.stderr == ""
    assert proc.stdout.splitlines() == [
        f"FAIL: {doc} is missing (required install-recipe surface)" for doc in (README, LOCKFILES, INSTALL)
    ]


@pytest.mark.parametrize(
    "recipe",
    [
        "pip install -r requirements.txt",
        "pip install -r backend/requirements.txt",
        "python -m pip install --requirement=backend\\requirements.txt",
    ],
)
def test_installation_guide_unlocked_install_fails(tmp_path, recipe):
    """INSTALLATION.md native recipes install only from a hash-pinned lock."""
    root = _checkout(tmp_path)
    _append(root, INSTALL, f"\n```bash\n{recipe}\n```\n")
    proc = _run(root)
    assert proc.returncode == 1, proc.stdout
    assert proc.stdout.startswith("FAIL: INSTALLATION.md installs from an unlocked requirement file"), proc.stdout


def test_installation_guide_documents_the_shipped_lock():
    text = (REPO / INSTALL).read_text(encoding="utf-8")
    assert "pip install --require-hashes -r requirements-lock.txt" in text
    assert "pip install --require-hashes -r backend/requirements-lock.txt" in text
    assert "requirements.txt\n" not in text.replace("requirements-lock.txt\n", "")


def test_unlocked_requirement_file_allowed_outside_installation_guide(tmp_path):
    root = _checkout(tmp_path)
    _append(root, README, "\n```\npip install -r backend/requirements-dev.txt\n```\n")
    assert _run(root).returncode == 0


# ── review follow-ups, round 2 (PR #1293 cubic) ─────────────────────────────


def test_install_value_options_match_pip():
    """Every value-taking ``pip install`` option of the installed pip is known."""
    import importlib.util

    install = pytest.importorskip("pip._internal.commands.install")
    command = install.InstallCommand("install", "summary")
    taking = {
        name
        for option in command.parser._get_all_options()
        if option.takes_value()
        for name in option._short_opts + option._long_opts
    }
    spec = importlib.util.spec_from_file_location("check_p05_install_recipes", SCRIPT)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    assert taking <= gate._VALUE_OPTIONS


@pytest.mark.parametrize(
    "options",
    ["--src d", "--abi cp311", "--implementation cp", "--global-option x", "-C k=v",
     "--config-settings k=v", "--root-user-action ignore", "--build-constraint b.txt"],
)
def test_install_option_values_are_not_counted_as_requirements(tmp_path, options):
    root = _checkout(tmp_path)
    _append(root, README, f"\n```\npip install --require-hashes {options} -r backend/requirements-lock.txt\n```\n")
    proc = _run(root)
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize(
    "unhashed", ["--editable=.", "--editable .", "-e .", "-e./backend", "--group dev", "--group=dev",
                 "--requirements-from-script tool.py"],
)
def test_editable_group_and_script_requirements_beside_a_lock_fail(tmp_path, unhashed):
    root = _checkout(tmp_path)
    _append(root, README, f"\n```\npip install -r backend/requirements-lock.txt {unhashed}\n```\n")
    proc = _run(root)
    assert proc.returncode == 1, proc.stdout
    assert proc.stdout.startswith("FAIL: backend/README.md mixes hashed and unhashed requirement files"), proc.stdout


@pytest.mark.parametrize(
    "recipe",
    ["pip install -r requirements.in", "pip install -r backend/requirements", "pip install --requirement=reqs.lock"],
)
def test_installation_guide_any_non_lock_requirement_file_fails(tmp_path, recipe):
    root = _checkout(tmp_path)
    _append(root, INSTALL, f"\n```bash\n{recipe}\n```\n")
    proc = _run(root)
    assert proc.returncode == 1, proc.stdout
    assert proc.stdout.startswith("FAIL: INSTALLATION.md installs from an unlocked requirement file"), proc.stdout
