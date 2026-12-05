"""Tests for the email ingestion documentation quality gate."""

import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[2]
RESULT = "Result: Email rejected because the subject has no vault tag."


@pytest.fixture
def checker(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = spec_from_file_location(
        "check_p01_email_docs", REPO / "scripts" / "check_p01_email_docs.py"
    )
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    with monkeypatch.context() as loading:
        loading.setattr(sys, "dont_write_bytecode", True)
        spec.loader.exec_module(module)
    return module


def test_email_docs_gate_accepts_repository_example(checker: ModuleType) -> None:
    assert checker.main() == 0


@pytest.mark.parametrize(
    "adjacent_section",
    ["", f"\n### Creating Vaults\n\n{RESULT}\n"],
    ids=["incorrect-routing", "rejection-in-later-section"],
)
def test_email_docs_gate_requires_rejection_in_example_5(
    checker: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    adjacent_section: str,
) -> None:
    doc = tmp_path / "email-ingestion.md"
    doc.write_text(
        "#### Example 5: No Tags\n\n"
        "Result: Email routed to the Archive vault.\n"
        f"{adjacent_section}",
        encoding="utf-8",
    )
    monkeypatch.setattr(checker, "DOC", doc)

    assert checker.main() == 1
    assert "Example 5 must reject a missing vault tag" in capsys.readouterr().out
