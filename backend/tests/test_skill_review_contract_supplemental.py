"""Supplemental review-run and runner skill acceptance checks for #761/#762."""

from __future__ import annotations

import ast
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INITIALIZER = ROOT / ".opencode/skills/codebase-review-swarm/scripts/init-review-run.py"


def test_runner_guide_keeps_supported_cli_entry_points():
    guide = (ROOT / ".claude/skills/coding-agent/SKILL.md").read_text(encoding="utf-8")
    for invocation in ('codex exec "', 'claude -p "', 'opencode run "', 'pi -p "'):
        assert invocation in guide
    metadata = guide.split("---", maxsplit=2)[1]
    assert "openclaw" not in metadata.casefold()
    for control in ("run_in_background", "/tasks"):
        assert control in guide
    for obsolete in ("sessionId:", "process action:", "background:true"):
        assert obsolete not in guide


def test_auth_guide_checks_the_called_override_result_for_a_coroutine():
    skill = ROOT / ".agents/skills/authz-bridging-exceptions/SKILL.md"
    guide = skill.read_text(encoding="utf-8")
    example = guide.split("```python", maxsplit=1)[1].split("```", maxsplit=1)[0]
    statements = ast.parse(example).body
    assert isinstance(statements[0], ast.Assign)
    assert ast.unparse(statements[0]) == "result = user_override()"
    assert isinstance(statements[1], ast.Assign)
    assert ast.unparse(statements[1].value) == "await result if inspect.iscoroutine(result) else result"


@pytest.mark.parametrize("skill", ["module-test-isolation", "test-isolation-patterns"])
def test_isolation_guides_use_the_fastapi_db_override(skill):
    guide = (ROOT / ".agents/skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    assert "app.dependency_overrides[get_db]" in guide
    assert "exports " + chr(96) + "dependency_overrides" not in guide
    assert "SimpleConnectionPool(self.db_path)" in guide
    assert guide.index("connection.rollback()") < guide.index("pool.release_connection(connection)")


def test_vault_permission_guide_guard_rejects_a_reworded_standalone_claim(tmp_path):
    path = Path(".agents/skills/engineering-conventions/SKILL.md")
    guide = tmp_path / path
    guide.parent.mkdir(parents=True)
    guard = runpy.run_path(str(ROOT / "scripts/check_p04_conventions_skill.py"))["main"]
    current = (ROOT / path).read_text(encoding="utf-8")
    original = "gets the request connection from `Depends(get_db)` and passes it to `get_evaluate_policy(db)`"
    assert original in current
    guide.write_text(
        current.replace(original, "checks out a separate connection for policy evaluation"),
        encoding="utf-8",
    )
    assert guard(tmp_path) == 1
    guide.write_text(current, encoding="utf-8")
    assert guard(tmp_path) == 0


def test_review_initializer_rejects_a_multi_extension_device_alias():
    validate_run_id = runpy.run_path(str(INITIALIZER))["validate_run_id"]
    with pytest.raises(ValueError, match="reserved device name"):
        validate_run_id("con.a.b")


def test_review_initializer_decodes_git_root_as_a_filesystem_path(tmp_path, monkeypatch):
    git_root = runpy.run_path(str(INITIALIZER))["git_root"]
    repo = tmp_path / "workspace-é-計"

    def check_output(command, **kwargs):
        assert command == ["git", "rev-parse", "--show-toplevel"]
        output = os.fsencode(repo) + b"\n"
        return output.decode("cp1252") if kwargs.get("text") else output

    monkeypatch.setattr(subprocess, "check_output", check_output)
    assert git_root(tmp_path) == repo


def test_review_initializer_prints_a_unicode_path_under_legacy_stdio_encoding(tmp_path):
    repo = tmp_path / "workspace-é-計"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, timeout=10)
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    result = subprocess.run(
        [sys.executable, str(INITIALIZER), "--root", str(repo), "--run-id", "unicode"],
        env=env,
        check=True,
        stdout=subprocess.PIPE,
        timeout=15,
    )
    run_dir = repo / ".swarm/review-v8/runs/unicode"
    assert Path(result.stdout.decode("utf-8").strip()) == run_dir.resolve()
    assert (run_dir / "metadata.json").is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX filenames can contain non-UTF-8 bytes")
def test_review_initializer_prints_a_posix_path_with_a_non_utf8_byte(tmp_path):
    repo = tmp_path / os.fsdecode(b"workspace-\xff")
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, timeout=10)
    result = subprocess.run(
        [sys.executable, str(INITIALIZER), "--root", str(repo), "--run-id", "raw-path"],
        check=True,
        stdout=subprocess.PIPE,
        timeout=15,
    )
    run_dir = repo / ".swarm/review-v8/runs/raw-path"
    assert result.stdout.rstrip(b"\n") == os.fsencode(run_dir.resolve())
    assert (run_dir / "metadata.json").is_file()


@pytest.mark.parametrize("failed_call", ["root", "status", None])
def test_review_initializer_handles_git_launch_failure_and_keeps_metadata(
    failed_call, tmp_path, monkeypatch, capsys
):
    main = runpy.run_path(str(INITIALIZER))["main"]
    commit = "a" * 40
    git_outputs = {
        ("rev-parse", "--show-toplevel"): ("root", str(tmp_path)),
        ("status", "--porcelain"): ("status", ""),
        ("branch", "--show-current"): ("branch", "worktree-branch"),
        ("rev-parse", "HEAD"): ("head", commit),
    }

    def check_output(command, **kwargs):
        assert kwargs["timeout"] == 5
        name, output = git_outputs[tuple(command[1:])]
        if name == failed_call:
            raise FileNotFoundError("git could not be launched")
        return output

    monkeypatch.setattr(subprocess, "check_output", check_output)
    monkeypatch.setattr(
        sys, "argv", [str(INITIALIZER), "--root", str(tmp_path), "--run-id", "review.check"]
    )
    run_dir = tmp_path / ".swarm/review-v8/runs/review.check"

    if failed_call is not None:
        assert main() == 2
        assert not run_dir.exists()
        assert "Unable to determine" in capsys.readouterr().err
        return

    assert main() == 0
    metadata = json.loads((run_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["git_branch"] == "worktree-branch"
    assert metadata["git_head"] == commit
    assert metadata["dirty_worktree"] is False
