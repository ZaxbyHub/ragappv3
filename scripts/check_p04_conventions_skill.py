#!/usr/bin/env python3
"""Check the engineering skill's vault permission guidance."""

from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    skill = root / ".agents/skills/engineering-conventions/SKILL.md"
    if "still uses the standalone variant" in skill.read_text(encoding="utf-8"):
        print("FAIL: engineering-conventions SKILL.md contradicts conventions.md on require_vault_permission")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
