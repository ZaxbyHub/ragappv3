"""Execute the Python quality-contract command inventory recorded in ci.yml."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

root = Path(__file__).resolve().parents[3]
workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8").splitlines()
in_job = False
commands: list[str] = []
for line in workflow:
    if line == "  quality-contracts:":
        in_job = True
        continue
    if in_job and line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
        break
    if in_job and line.lstrip().startswith("run: python "):
        commands.append(line.strip()[len("run: "):])
if not commands:
    raise SystemExit("no quality-contract commands discovered")
receipt = {"schema": 1, "source": ".github/workflows/ci.yml#quality-contracts", "commands": []}
failed = False
for command in commands:
    started = time.monotonic()
    print(f"+ {command}", flush=True)
    completed = subprocess.run(command.split(), cwd=root, check=False)
    row = {"command": command, "exit_code": completed.returncode, "duration_seconds": round(time.monotonic() - started, 3)}
    receipt["commands"].append(row)
    failed = failed or completed.returncode != 0
receipt["command_count"] = len(commands)
receipt["passed"] = not failed
(root / "quality-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
print(f"quality contracts: {len(commands)} commands; passed={not failed}", flush=True)
sys.exit(1 if failed else 0)
