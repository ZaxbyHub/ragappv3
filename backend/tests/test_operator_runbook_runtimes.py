import importlib
from pathlib import Path


def test_installation_validator_rejects_wrong_bounded_python_minimum(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    checker = importlib.import_module("check_installation_doc")
    assert checker.python_version_findings("| Python | >=3.11, <3.14 | Backend runtime |\n") == []
    assert checker.python_version_findings("| Python | >=3.10, <3.14 | Backend runtime |\n")
