"""Regression contracts for engineering and generated skill documentation.

Issue #761 AC1 and AC14-AC23. AC24 and AC25 are already covered by
test_skill_tree_collapse.py's pointer-description and generated-survivor tests.
"""

from __future__ import annotations

import ast
import re
import runpy
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def read_repo_file(path: str) -> str:
    return (REPO / path).read_text(encoding="utf-8")


def test_ac1_engineering_skill_matches_vault_permission_contract() -> None:
    guard = runpy.run_path(str(REPO / "scripts/check_p04_conventions_skill.py"))
    conventions = read_repo_file("docs/engineering/conventions.md")

    assert guard["main"]() == 0
    assert "require_vault_permission" in conventions


def test_ac14_sqlite_pool_skill_citations_are_near_function_definitions() -> None:
    skill = read_repo_file(".opencode/skills/generated/scalability-sqlite-pool/SKILL.md")
    source_path = "backend/app/api/deps.py"
    source = read_repo_file(source_path).splitlines()

    citations = re.findall(
        rf"`([A-Za-z_]\w*)` at `{re.escape(source_path)}:(\d+)`", skill
    )
    assert citations, "the skill should retain its source citations"

    for function_name, line_text in citations:
        line_number = int(line_text)
        nearby_lines = source[max(0, line_number - 3) : line_number + 2]
        assert any(
            re.match(rf"\s*(?:async\s+)?def\s+{re.escape(function_name)}\b", line)
            for line in nearby_lines
        ), f"{function_name} citation at {source_path}:{line_number} is stale"


def test_ac15_locked_database_guidance_does_not_blame_connection_thread_flag() -> None:
    skill = read_repo_file(".opencode/skills/generated/python-async-sqlite/SKILL.md")
    row = next(line for line in skill.splitlines() if '"database is locked"' in line)

    assert "check_same_thread=False" not in row


def test_ac16_authz_skill_get_dependencies_are_defined_in_backend_app() -> None:
    skill = read_repo_file(".agents/skills/authz-bridging-exceptions/SKILL.md")
    dependency_names = set(re.findall(r"`(get_[a-zA-Z0-9_]+)`", skill))
    assert dependency_names, "the authz skill should identify its dependencies"

    definitions: set[str] = set()
    for path in (REPO / "backend" / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        definitions.update(
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        )

    assert dependency_names <= definitions


def test_ac17_auth_timestamp_skill_uses_real_password_reset_route_and_symbols() -> None:
    skill = read_repo_file(".agents/skills/auth-timestamp-invalidation/SKILL.md")
    users = read_repo_file("backend/app/api/routes/users.py")
    main = read_repo_file("backend/app/main.py")

    assert "PATCH /api/users/{user_id}/password" in skill
    assert 'router.patch("/{user_id}/password")' in users
    assert 'prefix="/api"' in main

    identifiers = set(re.findall(r"`([a-z][a-z0-9_]*_[a-z0-9_]+_[a-z0-9_]+)`", skill))
    missing = identifiers.copy()
    for root, pattern in (("backend/app", "*.py"), ("backend/tests", "*.py"), ("frontend/src", "*.ts*")):
        for path in (REPO / root).rglob(pattern):
            if not missing:
                break
            source = path.read_text(encoding="utf-8")
            missing.difference_update(name for name in tuple(missing) if re.search(rf"\b{name}\b", source))
    assert not missing, f"auth timestamp skill names missing identifiers: {sorted(missing)}"


def test_ac18_rate_limit_whitelist_example_sets_request_state_marker() -> None:
    skill = read_repo_file(
        ".opencode/skills/generated/fastapi-rate-limiting-integration/SKILL.md"
    )
    start = skill.index("class WhitelistLimiter")
    example = skill[start : start + 1800]

    assert "request.state.view_rate_limit" in example


def test_ac19_test_isolation_skills_do_not_override_unused_get_pool_dependency() -> None:
    for path in (
        ".agents/skills/module-test-isolation/SKILL.md",
        ".agents/skills/test-isolation-patterns/SKILL.md",
    ):
        skill = read_repo_file(path)
        assert "dependency_overrides[get_pool]" not in skill, path


def test_ac20_subprocess_safety_script_examples_have_bounded_calls() -> None:
    skill = read_repo_file(".agents/skills/subprocess-safety/SKILL.md")
    cited_scripts = set(
        re.findall(r"`(scripts/[A-Za-z0-9_.-]+\.py)`", skill)
    )
    assert cited_scripts, "the skill should identify an in-repo script example"

    for relative_path in cited_scripts:
        path = REPO / relative_path
        assert path.is_file(), f"cited script does not exist: {relative_path}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
                and node.func.attr in {"run", "check_output", "Popen"}
            ):
                assert any(keyword.arg == "timeout" for keyword in node.keywords), (
                    f"{relative_path}:{node.lineno} lacks a subprocess timeout"
                )


def test_ac21_frontend_testing_reference_matches_match_media_setup() -> None:
    setup = read_repo_file("frontend/src/test/setup.ts")
    reference = read_repo_file(
        ".agents/skills/ci-compatibility-audit/references/frontend-testing-gotchas.md"
    )

    assert "window.matchMedia" in setup
    assert "setup.ts` stubs `window.matchMedia`" in reference
    assert "setup.ts` does NOT stub it" not in reference


def test_ac22_frontend_api_client_references_point_to_existing_modules() -> None:
    skill_paths = (
        ".agents/skills/engineering-conventions/SKILL.md",
        ".agents/skills/subpath-deployment/SKILL.md",
        ".agents/skills/config-env-contract-check/SKILL.md",
    )
    for path in skill_paths:
        skill = read_repo_file(path)
        assert "frontend/src/lib/api.ts" not in skill, path

    assert (REPO / "frontend/src/lib/api/core.ts").is_file()


def test_ac23_subpath_skill_uses_backend_cors_setting_name() -> None:
    skill = read_repo_file(".agents/skills/subpath-deployment/SKILL.md")

    assert "BACKEND_CORS_ORIGINS" in skill
    assert not re.search(r"(?<!BACKEND_)`CORS_ORIGINS`", skill)
