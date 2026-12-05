"""Behavioral contracts for the codebase review run initializer."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_ROOT = REPO_ROOT / ".opencode" / "skills" / "codebase-review-swarm"
SCRIPT = SKILL_ROOT / "scripts" / "init-review-run.py"
PROTOCOL = SKILL_ROOT / "references" / "review-protocol-v8.2.md"


@pytest.fixture
def initializer():
    spec = importlib.util.spec_from_file_location("review_run_initializer", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def setup_git(monkeypatch, initializer, repo, *, status=""):
    """Provide deterministic git output while exercising the subprocess path."""

    def check_output(command, **kwargs):
        assert kwargs["timeout"] == 5
        if command[1:] == ["rev-parse", "--show-toplevel"]:
            return str(repo)
        if command[1:] == ["status", "--porcelain"]:
            if isinstance(status, Exception):
                raise status
            return status
        if command[1:] == ["branch", "--show-current"]:
            return "test-branch"
        if command[1:] == ["rev-parse", "HEAD"]:
            return "0123456789abcdef"
        raise AssertionError(f"Unexpected git command: {command!r}")

    monkeypatch.setattr(initializer.subprocess, "check_output", check_output)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(repo), "--run-id", "test-run"])


def test_ac6_all_protocol_ledgers_are_initialized(initializer, monkeypatch, tmp_path):
    setup_git(monkeypatch, initializer, tmp_path)
    assert initializer.main() == 0

    protocol = PROTOCOL.read_text(encoding="utf-8")
    tree = protocol.split("  ledgers/\n", 1)[1].split("  review-report.md", 1)[0]
    expected = set(re.findall(r"^    ([\w.-]+\.md)$", tree, re.MULTILINE))
    assert "review-depth-plan.md" in expected
    ledger_dir = tmp_path / ".swarm" / "review-v8" / "runs" / "test-run" / "ledgers"
    assert {path.name for path in ledger_dir.iterdir()} == expected

    # Reinitializing an existing run must preserve the review plan.
    plan = ledger_dir / "review-depth-plan.md"
    plan.write_text("preserve this plan\n", encoding="utf-8")
    assert initializer.main() == 0
    assert plan.read_text(encoding="utf-8") == "preserve this plan\n"


@pytest.mark.parametrize("run_id", ["run.", "run..", "CON.txt", "con.log", "COM1.ext", "LPT9.log"])
def test_ac7_windows_ambiguous_run_ids_are_rejected(initializer, run_id):
    with pytest.raises(ValueError):
        initializer.validate_run_id(run_id)


@pytest.mark.parametrize("run_id", [".", "..", "CON", "con", "COM1", "lpt9"])
def test_ac12_existing_invalid_run_ids_remain_rejected(initializer, run_id):
    with pytest.raises(ValueError):
        initializer.validate_run_id(run_id)


@pytest.mark.parametrize("run_id", ["run", "valid.123", "CONSOLE.txt", "COM10", "test-run_1"])
def test_ac12_valid_run_ids_remain_unchanged(initializer, run_id):
    assert initializer.validate_run_id(run_id) == run_id


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(["git", "status", "--porcelain"], 5),
        subprocess.CalledProcessError(1, ["git", "status", "--porcelain"]),
    ],
    ids=["timeout", "nonzero-exit"],
)
def test_ac8_unknown_git_status_fails_before_initialization(
    initializer, monkeypatch, tmp_path, capsys, failure
):
    setup_git(monkeypatch, initializer, tmp_path, status=failure)
    assert initializer.main() != 0
    assert "status" in capsys.readouterr().err.lower()
    assert not (tmp_path / ".swarm" / "review-v8" / "runs" / "test-run").exists()


@pytest.mark.parametrize("status, expected", [("", False), (" M tracked.py\n", True)])
def test_ac8_known_git_status_records_correct_state(
    initializer, monkeypatch, tmp_path, status, expected
):
    setup_git(monkeypatch, initializer, tmp_path, status=status)
    assert initializer.main() == 0
    metadata_path = tmp_path / ".swarm" / "review-v8" / "runs" / "test-run" / "metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata["dirty_worktree"] is expected
