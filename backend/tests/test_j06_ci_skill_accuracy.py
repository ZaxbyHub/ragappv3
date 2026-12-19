"""CI-facing agent skill contracts for issue #759.

The workflow is the source for job names, frontend scripts, and quality checks.
The assertions make each cited documentation surface independently checkable.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / ".agents" / "skills"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _skill(name: str) -> str:
    return _read(SKILLS / name / "SKILL.md")


def _ci() -> dict:
    return yaml.safe_load(_read(ROOT / ".github" / "workflows" / "ci.yml"))


def _runs(job: str) -> list[str]:
    return [str(step.get("run", "")) for step in _ci()["jobs"][job]["steps"]]


def _runtime_checker():
    path = ROOT / "scripts" / "check_runtime_contract.py"
    spec = importlib.util.spec_from_file_location("runtime_contract_for_j06", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_running_tests_does_not_claim_targeted_ci_subset():
    backend_runs = "\n".join(_runs("backend"))
    assert re.search(r"\bpytest\b[^\n]*\btests/", backend_runs)
    text = _skill("running-tests")
    assert not re.search(
        r"(?is)CI runs\s*\*\*only a (?:narrow )?targeted subset|"
        r"CI does\s*\*\*not\*\*\s*run the whole backend suite",
        text,
    )


def test_skills_do_not_call_coverage_non_blocking():
    config = _read(ROOT / "backend" / "pyproject.toml")
    assert re.search(r"(?m)^\s*fail_under\s*=\s*\d+", config)
    for name in ("ci-fix-monitor", "tech-debt-ci-review"):
        assert not re.search(
            r"cannot fail the job|informational coverage", _skill(name), re.I
        ), name


def test_ci_compat_audit_names_every_frontend_npm_step():
    commands = set(re.findall(r"\bnpm\s+run\s+([\w:-]+)", "\n".join(_runs("frontend"))))
    assert commands, "workflow frontend job should expose npm run commands"
    text = _skill("ci-compatibility-audit")
    documented = set(re.findall(r"\bnpm\s+run\s+([\w:-]+)", text))
    missing = sorted(commands - documented)
    assert not missing, f"frontend npm scripts missing from skill: {missing}"


def test_ci_compat_audit_names_every_ci_job():
    ci_text = _read(ROOT / ".github" / "workflows" / "ci.yml")
    names = _runtime_checker()._ci_job_display_names(ci_text)
    assert names, "runtime contract parser returned no CI job names"
    text = _skill("ci-compatibility-audit")
    missing = [name for name in names if name not in text]
    assert not missing, f"CI display names missing from skill: {missing}"


def test_commit_pr_names_ruff_and_contract_scripts():
    text = _skill("commit-pr")
    missing = [term for term in ("ruff check", "scripts/check_") if term not in text]
    assert not missing, f"backend pre-push gates missing from commit-pr: {missing}"


def test_contributing_skills_do_not_claim_four_ci_jobs():
    for path in (
        SKILLS / "contributing" / "SKILL.md",
        ROOT / ".opencode" / "contributing" / "SKILL.md",
    ):
        text = _read(path)
        assert not re.search(
            r"(?i)(?:four|4)\s+(?:real\s+)?(?:CI\s+)?(?:jobs|gates)\b", text
        ), str(path)


def test_opencode_contributing_is_pointer_or_identical():
    canonical = SKILLS / "contributing" / "SKILL.md"
    adapter = ROOT / ".opencode" / "contributing" / "SKILL.md"
    text = _read(adapter)
    assert text == _read(canonical) or (
        len(text.splitlines()) <= 30 and ".agents/skills/contributing/SKILL.md" in text
    ), "opencode contributing must point to, or equal, its canonical skill"


def test_tech_debt_ci_review_names_every_contract_script():
    runs = "\n".join(_runs("quality-contracts"))
    scripts = set(re.findall(r"scripts/(check_[\w]+\.py)\b", runs))
    assert scripts, "quality-contracts should run scripts/check_*.py scripts"
    text = _skill("tech-debt-ci-review")
    missing = sorted(name for name in scripts if name not in text)
    assert not missing, f"quality contract scripts missing from skill: {missing}"


def test_writing_tests_load_bearing_stubs_are_really_omitted():
    requirements = _read(ROOT / "backend" / "requirements-ci.txt")
    installed = {
        name
        for name in ("lancedb", "pyarrow", "unstructured")
        if re.search(rf"(?im)^\s*{re.escape(name)}(?:\[|[<>=!~;\s]|$)", requirements)
    }
    assert installed, "expected real installed dependencies in requirements-ci.txt"
    text = _skill("writing-tests")
    paragraphs = re.split(r"\n\s*\n", text)
    claims = [
        paragraph
        for paragraph in paragraphs
        if re.search(r"load.bearing", paragraph, re.I)
        and re.search(r"(?:omits|excluded|not installed|absent)", paragraph, re.I)
    ]
    for paragraph in claims:
        for name in installed:
            assert not re.search(
                rf"(?is)\b{re.escape(name)}\b[^\n]{{0,100}}load.bearing",
                paragraph,
            ), f"{name} is installed but described as load-bearing due to omission"
