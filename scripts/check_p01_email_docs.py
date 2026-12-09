"""Check that the no-tags email example matches vault resolution behavior."""

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "email-ingestion.md"
FAILURE = "FAIL: email-ingestion.md Example 5 routes untagged mail to Default vault"
REJECTION = "Result: Email rejected because the subject has no vault tag."


def main() -> int:
    try:
        text = DOC.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        print(f"FAIL: cannot read docs/email-ingestion.md ({type(exc).__name__})")
        return 1

    heading = re.search(r"^#### Example 5: No Tags$", text, re.MULTILINE)
    if heading is None:
        print("FAIL: email-ingestion.md is missing Example 5: No Tags")
        return 1
    block = re.split(r"^#{1,4} ", text[heading.end():], maxsplit=1, flags=re.MULTILINE)[0]
    if "Default vault" in block:
        print(FAILURE)
        return 1
    if REJECTION not in block.splitlines():
        print("FAIL: email-ingestion.md Example 5 must reject a missing vault tag")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
