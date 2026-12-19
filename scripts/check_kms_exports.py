"""Check that public functions in the KMS route module are wired to its router.

Run from the repository root with the backend environment active:
    python scripts/check_kms_exports.py

Valid application settings are required to import the router. The audit
never starts the application or listens for requests.
"""

import inspect
import sys
from pathlib import Path
from types import ModuleType

from fastapi.routing import APIRoute


def unused_kms_exports(module: ModuleType) -> list[str]:
    """Find module-defined public functions absent from the router's call graph."""
    pending = [
        route.dependant for route in module.router.routes if isinstance(route, APIRoute)
    ]
    registered = set()
    while pending:
        dependant = pending.pop()
        registered.add(id(dependant.call))
        pending.extend(dependant.dependencies)

    return sorted(
        name
        for name, function in vars(module).items()
        if not name.startswith("_")
        and inspect.isfunction(function)
        and function.__module__ == module.__name__
        and id(function) not in registered
    )


def main() -> int:
    from app.api.routes import kms

    unused = unused_kms_exports(kms)
    for name in unused:
        print(f"Unused KMS route export: {name}", file=sys.stderr)
    return int(bool(unused))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    raise SystemExit(main())
