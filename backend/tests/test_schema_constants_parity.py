"""Retirement pins for the copied schema module removed by #1071."""

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_ROOT = REPO_ROOT / "backend" / "tests"
RETIRED_MODULES = {"backend.tests.schema_constants", "tests.schema_constants", "schema_constants"}


def _imports_retired_schema(node: ast.AST) -> bool:
    """Recognize static imports and literal dynamic imports of the retired module."""
    match node:
        case ast.Import(names=names):
            return any(alias.name in RETIRED_MODULES for alias in names)
        case ast.ImportFrom(module=module, names=names):
            return module in RETIRED_MODULES or (
                module in (None, "backend.tests", "tests")
                and any(alias.name == "schema_constants" for alias in names)
            )
        case ast.Call(
            func=(
                ast.Name(id="__import__" | "import_module")
                | ast.Attribute(value=ast.Name(id="importlib"), attr="import_module")
            ),
            args=[ast.Constant(value=str() as module), *_],
        ):
            return module.lstrip(".") in RETIRED_MODULES
        case _:
            return False


def _schema_constant_imports() -> list[tuple[str, int]]:
    """Return source locations importing the retired module."""
    imports = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if _imports_retired_schema(node):
                imports.append((str(path.relative_to(TESTS_ROOT)), node.lineno))
    return imports


@pytest.mark.parametrize(
    ("source", "detected"),
    [
        ("import backend.tests.schema_constants", True),
        ("from backend.tests.schema_constants import TEST_SCHEMA", True),
        ("from backend.tests import schema_constants", True),
        ("from tests.schema_constants import TEST_SCHEMA", True),
        ("from .schema_constants import TEST_SCHEMA", True),
        ("from . import schema_constants", True),
        ('importlib.import_module("backend.tests.schema_constants")', True),
        ('import_module(".schema_constants", __package__)', True),
        ('__import__("tests.schema_constants")', True),
        ("import backend.tests.user_route_helpers", False),
        ("from app import schema_constants", False),
        ('"backend.tests.schema_constants"', False),
    ],
)
def test_schema_constants_import_detector(source: str, detected: bool) -> None:
    assert any(map(_imports_retired_schema, ast.walk(ast.parse(source)))) is detected


def test_test_schema_import_census_is_retired():
    """No test should import the retired schema module."""
    imports = _schema_constant_imports()
    assert imports == [], f"retired schema imports remain: {imports}"


def test_schema_constants_module_is_retired():
    """Pin deletion of the retired shared schema module."""
    module_path = TESTS_ROOT / "schema_constants.py"
    assert not module_path.exists(), (
        f"{module_path.relative_to(REPO_ROOT)} remains; production schema "
        "fixtures must use init_db + run_migrations"
    )
