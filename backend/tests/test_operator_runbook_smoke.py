"""Structural counterparts to the CPU-only runbook smoke executed in CI."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _smoke_step():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"].get("runbook-smoke")
    assert job, "runbook-smoke job is missing"
    assert isinstance(job.get("timeout-minutes"), int)
    command = next(
        (step["run"].strip() for step in job["steps"] if "runbook_smoke.sh" in step.get("run", "")),
        "",
    )
    assert command == "bash scripts/runbook_smoke.sh"
    return (ROOT / "scripts/runbook_smoke.sh").read_text(encoding="utf-8")


def test_cpu_smoke_runs_documented_embedding_recipe():
    script = _smoke_step()
    assert "docker-compose.cpu.yml" in script
    assert "test-embedding.sh" in script
    assert "docs/release.md" in script
    assert "Embedding dimension: 3" in script


def test_cpu_smoke_replays_backup_and_restore():
    script = _smoke_step()
    assert "scripts/backup_set.py" in script
    assert "scripts/restore.py" in script
    assert script.index("scripts/backup_set.py") < script.index("scripts/restore.py")
    assert "verify-restored" in script


def test_cpu_smoke_checks_graceful_exit():
    script = _smoke_step()
    assert "stop knowledgevault" in script
    assert ".State.ExitCode" in script
    assert "Shutting down" in script
