"""Container diagnostic: decode the nul-heavy schema bytes and report.

Prints the decoded text prefix, NUL count, and length, then attempts
SchemaParser().parse on the same bytes written to a temp file. Used by
the Windows container CI probe to compare container vs local decode.
"""

import inspect
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.schema_parser import SchemaParser  # noqa: E402

DATA = (
    b"C\x00R\x00E\x00A\x00T\x00E\x00 \x00T\x00A\x00B\x00L\x00E"
    b"\x00 \x00t\x00 \x00(\x00i\x00 \x00I\x00N\x00T\x00)\x00;\x00\n"
)


def main() -> None:
    print("=== parse source ===")
    print(inspect.getsource(SchemaParser.parse))
    print("=== _decode source ===")
    print(inspect.getsource(SchemaParser._decode.__func__))
    try:
        text = SchemaParser._decode(DATA)
        print("DECODED", repr(text[:40]), "nulcount", text.count("\x00"), "len", len(text))
    except Exception:  # noqa: BLE001 - diagnostic reports any raise
        print("DECODE_RAISED")
        traceback.print_exc()
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "binary_payload.sql"
        p.write_bytes(DATA)
        actual = p.read_bytes()
        print("READBACK_LEN", len(actual))
        if actual != DATA:
            raise RuntimeError("SQL fixture bytes changed on disk")
        try:
            chunks = SchemaParser().parse(str(p))
            print("PARSE_OK", len(chunks))
        except Exception as exc:  # noqa: BLE001 - diagnostic reports any raise
            print("PARSE_RAISED", type(exc).__name__, str(exc))


if __name__ == "__main__":
    main()
