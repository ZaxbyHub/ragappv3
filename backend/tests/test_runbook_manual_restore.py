"""Exercise the cold-copy restore example against disposable data."""

import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "admin-guide.md"


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"), reason="Requires POSIX Bash"
)
@pytest.mark.parametrize("stale_name", ["app.db-wal", ".hidden"])
def test_manual_restore_requires_empty_destination_and_preserves_backup_sidecars(tmp_path, stale_name):
    text = GUIDE.read_text(encoding="utf-8")
    section = text.split("3. Restore data on Linux or macOS", 1)[1].split("4. Start KnowledgeVault", 1)[0]
    match = re.search(r"```bash[ \t]*\n(.*?)\n[ \t]*```", section, re.S)
    assert match
    snippet = textwrap.dedent(match.group(1))
    backup = tmp_path / "backup with spaces"
    source = backup / "data"
    source.mkdir(parents=True)
    (source / "app.db").write_text("backup database", encoding="utf-8")
    (source / "app.db-wal").write_text("backup sidecar", encoding="utf-8")
    (source / ".marker").write_text("backup hidden", encoding="utf-8")
    (backup / ".env").write_text("BACKUP=1", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    destination = project / "data directory"
    destination.mkdir()
    stale = destination / stale_name
    stale.write_text("stale", encoding="utf-8")
    snippet = snippet.replace(
        'BACKUP_PATH="/path/to/extracted/knowledgevault_backup_..."',
        f"BACKUP_PATH={shlex.quote(str(backup))}",
        1,
    )
    snippet = snippet.replace('DATA_DIR="./data"', f"DATA_DIR={shlex.quote(str(destination))}", 1)
    blocked = subprocess.run(
        ["bash", "-c", snippet], cwd=project, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=15, check=False,
    )
    assert blocked.returncode != 0
    assert stale.read_text(encoding="utf-8") == "stale"
    assert not (destination / "app.db").exists()
    assert not (project / ".env").exists()

    stale.unlink()
    restored = subprocess.run(
        ["bash", "-c", snippet], cwd=project, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=15, check=False,
    )
    assert restored.returncode == 0
    assert (destination / "app.db").read_text(encoding="utf-8") == "backup database"
    assert (destination / "app.db-wal").read_text(encoding="utf-8") == "backup sidecar"
    assert (destination / ".marker").read_text(encoding="utf-8") == "backup hidden"
    assert (project / ".env").read_text(encoding="utf-8") == "BACKUP=1"
