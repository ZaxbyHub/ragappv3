"""Behavioral coverage for the frozen G02 connection result type gate."""

import runpy
import shutil
from pathlib import Path

import pytest


@pytest.fixture
def checker_tree(tmp_path):
    """Place the real gate script beside an isolated frontend source tree."""
    repository = Path(__file__).resolve().parents[2]
    script = tmp_path / "scripts" / "check_g02_connection_result_type.py"
    script.parent.mkdir()
    shutil.copyfile(
        repository / "scripts" / "check_g02_connection_result_type.py", script
    )

    source = tmp_path / "frontend" / "src" / "lib" / "api" / "health.ts"
    source.parent.mkdir(parents=True)
    return script, source


@pytest.mark.parametrize(
    ("reranker_field", "expected"),
    [
        ("reranker?: ConnectionCheck;", 0),
        ("reranker: ConnectionCheck;", 1),
        ("", 1),
        ("reranker?: string;", 1),
    ],
)
def test_g02_gate_requires_optional_typed_reranker(
    checker_tree, reranker_field, expected, capsys
):
    """The CI gate accepts only an optional reranker with the typed result."""
    script, source = checker_tree
    source.write_text(
        "interface ConnectionTestResult {\n"
        f"  {reranker_field}\n"
        "}\n",
        encoding="utf-8",
    )

    checker = runpy.run_path(str(script))

    assert checker["main"]() == expected
    if expected:
        assert "MISSING reranker" in capsys.readouterr().out
