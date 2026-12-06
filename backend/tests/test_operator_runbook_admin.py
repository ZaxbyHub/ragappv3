"""Frozen baseline checks for operator runbook admin acceptance criteria #755.

These inspect executable examples and Compose contract rather than running
operator commands. AC9 and AC10 are expected to fail at base 94b171b (the
backup example changes cwd before Compose restart; the image update example
does not rebuild). AC8 is already satisfied at base. AC14 is expected to fail
at base because rejected email attachments are only logged at DEBUG, including
the raw MIME rejection detail.
"""

import logging
import re
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

from app.services.email_service import EmailIngestionService

REPO_ROOT = Path(__file__).resolve().parents[2]
ADMIN_GUIDE = REPO_ROOT / "docs" / "admin-guide.md"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"


def _section(text: str, heading: str, next_heading: str) -> str:
    start = text.index(heading)
    end = text.index(next_heading, start)
    return text[start:end]


def _first_fenced_block(section: str, language: str = "bash") -> str:
    match = re.search(
        rf"```{re.escape(language)}\s*\n(.*?)\n```",
        section,
        flags=re.DOTALL,
    )
    assert match, f"no {language} command block found"
    return match.group(1)


def test_admin_data_paths_match_compose_host_mount_contract():
    """AC8: host data root and container paths agree with Compose."""
    compose = COMPOSE_FILE.read_text(encoding="utf-8")
    guide = ADMIN_GUIDE.read_text(encoding="utf-8")
    compose_volume = re.search(
        r"(?m)^\s*- \$\{HOST_DATA_DIR:-\./data\}:/app/data\s*$",
        compose,
    )
    assert compose_volume, "Compose must bind the host data directory at /app/data"

    data_locations = _section(guide, "## Data Locations", "## Updates")
    assert "./data" in data_locations, "document the default host-side data path"
    assert "/app/data" in data_locations, "document the in-container data path"
    assert "HOST_DATA_DIR" in data_locations, "document the host override"
    for name in ("admin-guide.md", "release.md", "email-ingestion.md"):
        doc = (REPO_ROOT / "docs" / name).read_text(encoding="utf-8")
        assert "/data/knowledgevault" not in doc, name


def test_backup_restart_keeps_compose_project_context_after_changing_directory():
    """AC9: the backup's final Compose command still targets the project."""
    guide = ADMIN_GUIDE.read_text(encoding="utf-8")
    backup = _section(guide, "**backup.sh", "**backup.ps1")
    lines = _first_fenced_block(backup).splitlines()
    backup_cd = next(
        (i for i, line in enumerate(lines) if re.search(r"\bcd\s+.*BACKUP_DIR", line)),
        None,
    )
    compose_up = next(
        (i for i, line in enumerate(lines) if re.search(r"\bdocker compose up\b", line)),
        None,
    )
    assert backup_cd is not None and compose_up is not None
    assert backup_cd < compose_up, "the backup example should archive before restart"

    context = "\n".join(lines[backup_cd + 1 : compose_up + 1])
    has_project_dir = re.search(r"--project-directory\s+[^\s]+", context)
    has_explicit_compose_file = re.search(r"docker compose\s+-f\s+[^\s]+", context)
    returns_to_project = re.search(r"(?m)^\s*cd\s+.*PROJECT_DIR", context)
    assert has_project_dir or has_explicit_compose_file or returns_to_project, (
        "docker compose up runs after cd into BACKUP_DIR without restoring or "
        "specifying the Compose project context"
    )


def test_docker_image_update_includes_rebuild():
    """AC10: updating application images includes a Compose build step."""
    guide = ADMIN_GUIDE.read_text(encoding="utf-8")
    updates = _section(guide, "### Docker Image Updates", "## Health Checks")
    commands = _first_fenced_block(updates)
    assert re.search(r"(?m)^\s*docker compose build(?:\s|$)", commands), (
        "Docker Image Updates must rebuild the application image before restart"
    )


async def test_rejected_email_attachment_logs_bounded_info_category(caplog):
    """AC14: rejection is INFO and excludes raw attachment/sender details."""
    import app.services.email_service as email_service_module

    sender = "private-sender-755@example.test"
    filename = "payroll-secret-755.exe"
    raw_mime = "application/x-msdownload"
    msg = EmailMessage()
    msg["Subject"] = "Routine update [Vault755]"
    msg["From"] = sender
    msg.set_content("There is a document attached.")
    msg.add_attachment(
        b"fixture payload",
        maintype="application",
        subtype="x-msdownload",
        filename=filename,
    )
    raw_email = msg.as_bytes()

    class FakeIMAP:
        async def uid(self, command, uid, query, *store_args):
            if command == "STORE":
                return SimpleNamespace(result="OK", lines=[])
            assert command == "FETCH"
            if "RFC822.SIZE" in query:
                lines = [f"{uid} FETCH (UID {uid} RFC822.SIZE {len(raw_email)})".encode()]
            else:
                lines = [
                    f"{uid} FETCH (UID {uid} BODY[] {{{len(raw_email)}}}".encode(),
                    raw_email,
                    b")",
                    b"a1 OK Fetch completed",
                ]
            return SimpleNamespace(result="OK", lines=lines)

    service = EmailIngestionService(
        settings=SimpleNamespace(
            imap_allowed_mime_types={"application/pdf"},
            imap_max_attachment_size=1024,
        ),
        pool=None,
        background_processor=None,
    )

    async def resolve_vault(_name):
        return 755

    service._resolve_vault_id = resolve_vault
    logger_name = email_service_module.logger.name
    with caplog.at_level(logging.INFO, logger=logger_name):
        await service._process_email(FakeIMAP(), "755")

    records = [
        record
        for record in caplog.records
        if record.name == logger_name and record.levelno == logging.INFO
    ]
    rejection = [
        record
        for record in records
        if "attachment" in record.getMessage().lower()
        and any(token in record.getMessage().lower() for token in ("reject", "skip"))
    ]
    assert len(rejection) == 1, f"expected one INFO rejection category, got {records!r}"
    message = rejection[0].getMessage()
    assert "disallowed_mime_type" in message.lower()
    assert filename not in message
    assert sender not in message
    assert raw_mime not in message
