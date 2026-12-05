"""Guard SettingsResponse and frontend fallbacks against Settings defaults."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.api.routes.settings import SettingsResponse
from app.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_STORE_PATH = REPO_ROOT / "frontend/src/stores/useSettingsStore.ts"

_FROM_SETTINGS = re.compile(
    r"function\s+fromSettings\s*\(settings:\s*SettingsResponse\)"
    r"\s*:\s*SettingsFormData\s*\{(?P<body>.*?)\n\}",
    re.DOTALL,
)
_DEFAULT_FORM_DATA = re.compile(
    r"const\s+defaultFormData:\s*SettingsFormData\s*=\s*"
    r"\{(?P<body>.*?)^\};",
    re.DOTALL | re.MULTILINE,
)
_LITERAL_FALLBACK = re.compile(
    r"(?m)^\s*(?P<field>[A-Za-z_]\w*)\s*:\s*"
    r"settings\.(?P=field)\s*\?\?\s*"
    r"(?P<value>true|false|-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*,"
)
_OBJECT_LITERAL = re.compile(
    r"(?m)^\s*(?P<field>[A-Za-z_]\w*)\s*:\s*"
    r"(?P<value>true|false|-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*,"
)


def _literal_value(raw: str) -> bool | int | float:
    if raw in {"true", "false"}:
        return raw == "true"
    return float(raw) if any(c in raw for c in ".eE") else int(raw)


def _settings() -> Settings:
    # Match the repository's settings tests: ignore dotenv files while
    # retaining the test environment established by conftest.py.
    return Settings(_env_file=None)


def _frontend_literal_fallbacks() -> dict[str, Any]:
    source = FRONTEND_STORE_PATH.read_text(encoding="utf-8")
    match = _FROM_SETTINGS.search(source)
    assert match is not None, "fromSettings(SettingsResponse) mapping was not found"
    return {
        item.group("field"): _literal_value(item.group("value"))
        for item in _LITERAL_FALLBACK.finditer(match.group("body"))
    }


def _frontend_seed_defaults() -> dict[str, Any]:
    source = FRONTEND_STORE_PATH.read_text(encoding="utf-8")
    match = _DEFAULT_FORM_DATA.search(source)
    assert match is not None, "defaultFormData seed object was not found"
    return {
        item.group("field"): _literal_value(item.group("value"))
        for item in _OBJECT_LITERAL.finditer(match.group("body"))
    }


def _same_default(frontend: Any, backend: Any) -> bool:
    # Python considers bools equal to 0 and 1; keep their JSON types distinct.
    if isinstance(frontend, bool) or isinstance(backend, bool):
        return type(frontend) is bool and type(backend) is bool and frontend is backend
    return frontend == backend


def test_settings_response_class_defaults_match_backend_settings() -> None:
    settings = _settings()
    # Pydantic exposes both positional and keyword defaults in normalized
    # form, including values defined by constants or arithmetic expressions.
    common = SettingsResponse.model_fields.keys() & Settings.model_fields.keys()
    factories = {
        name for name in common
        if SettingsResponse.model_fields[name].default_factory is not None
    }
    assert not factories, f"SettingsResponse defaults use dynamic factories: {factories}"
    comparable = {
        name: SettingsResponse.model_fields[name].default
        for name in common
        if not SettingsResponse.model_fields[name].is_required()
    }

    assert comparable, "no SettingsResponse defaults overlapping Settings were found"
    expected_fields = {
        "max_distance_threshold",
        "reranking_enabled",
        "reranker_top_n",
        "hybrid_alpha",
    }
    assert expected_fields <= comparable.keys(), (
        "SettingsResponse default scan missed known overlapping fields: "
        f"{expected_fields - comparable.keys()}"
    )
    mismatches = {
        name: (response_default, getattr(settings, name))
        for name, response_default in comparable.items()
        if not _same_default(response_default, getattr(settings, name))
    }
    assert not mismatches, (
        "SettingsResponse class defaults differ from Settings(): "
        f"{mismatches}"
    )


def test_from_settings_fallbacks_match_backend_settings() -> None:
    settings = _settings()
    fallbacks = _frontend_literal_fallbacks()
    settings_fields = Settings.model_fields

    # These known shared mappings make a parser or source-shape change fail
    # loudly instead of allowing an empty/partial scan to pass vacuously.
    required_mappings = {
        "retrieval_top_k",
        "auto_scan_enabled",
        "max_distance_threshold",
        "reranking_enabled",
        "reranker_top_n",
        "hybrid_search_enabled",
        "hybrid_alpha",
    }
    assert required_mappings <= fallbacks.keys(), (
        "fromSettings literal fallback scan missed known mappings: "
        f"{required_mappings - fallbacks.keys()}"
    )

    comparable = {
        name: value for name, value in fallbacks.items() if name in settings_fields
    }
    assert comparable, "no recognized fromSettings fallbacks overlap Settings"
    mismatches = {
        name: (frontend_default, getattr(settings, name))
        for name, frontend_default in comparable.items()
        if not _same_default(frontend_default, getattr(settings, name))
    }
    assert not mismatches, (
        "fromSettings literal fallbacks differ from Settings(): "
        f"{mismatches}"
    )

def test_default_form_data_seed_and_reset_defaults_match_backend_settings() -> None:
    settings = _settings()
    seed_defaults = _frontend_seed_defaults()
    required_fields = {
        "retrieval_top_k",
        "auto_scan_enabled",
        "max_distance_threshold",
        "reranking_enabled",
        "reranker_top_n",
        "hybrid_search_enabled",
        "hybrid_alpha",
    }
    assert required_fields <= seed_defaults.keys(), (
        "defaultFormData seed scan missed known reset defaults: "
        f"{required_fields - seed_defaults.keys()}"
    )
    seed_mismatches = {
        name: (seed_defaults[name], getattr(settings, name))
        for name in required_fields
        if not _same_default(seed_defaults[name], getattr(settings, name))
    }
    assert not seed_mismatches, (
        "defaultFormData seed/reset defaults differ from Settings(): "
        f"{seed_mismatches}"
    )

    source = FRONTEND_STORE_PATH.read_text(encoding="utf-8")
    reset_state = source.split("resetState: () => {", maxsplit=1)
    assert len(reset_state) == 2, "settings store resetState action was not found"
    reset_block = reset_state[1].split("\n  },", maxsplit=1)[0]
    assert re.search(
        r"formData:\s*\{\s*\.\.\.defaultFormData\s*\}", reset_block
    ), "resetState no longer resets from defaultFormData"
