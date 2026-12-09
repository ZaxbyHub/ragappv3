"""Verify the optional reranker result stays typed as a connection check."""

import re
from pathlib import Path


def main() -> int:
    source = (
        Path(__file__).resolve().parents[1] / "frontend/src/lib/api/health.ts"
    ).read_text(encoding="utf-8")
    interface = re.search(r"\binterface ConnectionTestResult\s*\{([^}]*)\}", source)
    if interface and re.search(
        r"^\s*reranker\?\s*:\s*ConnectionCheck\s*;", interface[1], re.M
    ):
        return 0
    print("MISSING reranker in ConnectionTestResult")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
