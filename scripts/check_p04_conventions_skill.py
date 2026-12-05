#!/usr/bin/env python3
"""Check the engineering skill's vault permission guidance."""

from pathlib import Path


def main(root: Path | None = None) -> int:
    root = root if root is not None else Path(__file__).resolve().parents[1]
    skill = root / ".agents/skills/engineering-conventions/SKILL.md"
    text = skill.read_text(encoding="utf-8")
    if "still uses the standalone variant" in text:
        print("FAIL: engineering-conventions SKILL.md contradicts conventions.md on require_vault_permission")
        return 1
    required = (
        "`require_vault_permission`",
        "`Depends(get_db)`",
        "passes it to `get_evaluate_policy(db)`",
    )
    if not any(all(term in paragraph for term in required) for paragraph in text.split("\n\n")):
        print("FAIL: engineering-conventions SKILL.md must describe the request connection passed to get_evaluate_policy(db)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
