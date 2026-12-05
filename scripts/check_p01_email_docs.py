"""Check that the no-tags email example matches vault resolution behavior."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "email-ingestion.md"
FAILURE = "FAIL: email-ingestion.md Example 5 routes untagged mail to Default vault"


def main() -> int:
    try:
        text = DOC.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        print(f"FAIL: cannot read docs/email-ingestion.md ({type(exc).__name__})")
        return 1

    heading = "#### Example 5: No Tags"
    start = text.find(heading)
    if start < 0:
        print("FAIL: email-ingestion.md is missing Example 5: No Tags")
        return 1
    following = text.find("#### ", start + len(heading))
    block = text[start:] if following < 0 else text[start:following]
    if "Default vault" in block:
        print(FAILURE)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
