"""Service-only configuration. Never load Meridian's settings or .env file."""
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


def _private_terms_from_env() -> tuple[str, ...]:
    raw = os.getenv("GENERAL_CHAT_PRIVATE_TERMS", "")[:8_192]
    terms: list[str] = []
    for item in raw.split(",")[:64]:
        term = item.strip()
        if term:
            terms.append(term[:120])
    return tuple(terms)


def _optional_choice(name: str, choices: set[str]) -> str | None:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return None
    if value not in choices:
        raise ValueError(f"Invalid {name}")
    return value


@dataclass
class Config:
    data_dir: Path = Path(os.getenv("GENERAL_CHAT_DATA", "/var/lib/general-chat"))
    static_dir: Path = Path(os.getenv("GENERAL_CHAT_STATIC", "/app/static"))
    grant_dir: Path = Path(os.getenv("GENERAL_CHAT_GRANTS", "/run/grants"))
    model_url: str = os.getenv("GENERAL_CHAT_MODEL_URL", "")
    planner_reasoning_effort: str | None = _optional_choice(
        "GENERAL_CHAT_PLANNER_REASONING_EFFORT", {"none", "minimal", "low", "medium", "high"}
    )
    planner_enable_thinking: str | None = _optional_choice(
        "GENERAL_CHAT_PLANNER_ENABLE_THINKING", {"true", "false"}
    )
    parser_url: str = os.getenv("GENERAL_CHAT_PARSER_URL", "")
    models: tuple[str, ...] = tuple(
        name.strip() for name in os.getenv("GENERAL_CHAT_MODELS", "").split(",") if name.strip()
    )
    private_terms: tuple[str, ...] = _private_terms_from_env()
    endpoints: tuple[str, ...] = tuple(os.getenv("GENERAL_CHAT_MCP_ENDPOINTS", "").split(","))
    donsetch_url: str = ""

    def configured(self) -> bool:
        parts = urlsplit(self.model_url)
        return bool(
            self.models and parts.hostname and parts.scheme in {"http", "https"}
            and not parts.query and not parts.fragment and "@" not in self.model_url
            and parts.path.rstrip("/") == "/v1"
            and self.data_dir.is_absolute() and self.grant_dir.is_absolute()
            and self.data_dir.resolve() != self.grant_dir.resolve()
        )


settings = Config()
