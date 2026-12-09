"""Regression checks for issues found during operator-runbook PR feedback."""

import logging
import re
import shlex
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

from app.services.email_service import EmailIngestionService

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / "docs" / "release.md"
ADMIN = ROOT / "docs" / "admin-guide.md"


def _section(text: str, heading: str, next_heading: str) -> str:
    start = text.index(heading)
    end = text.index(next_heading, start)
    return text[start:end]


def _fenced_blocks(text: str) -> list[str]:
    return re.findall(r"```bash\s*\n(.*?)```", text, flags=re.DOTALL)


def _curl_invocations(block: str) -> list[list[str]]:
    commands: list[str] = []
    pending: list[str] = []
    for line in block.splitlines():
        if not pending:
            match = re.search(r"\bcurl\b", line)
            if not match:
                continue
            line = line[match.start() :]
        pending.append(line.rstrip().removesuffix("\\").rstrip())
        if line.rstrip().endswith("\\"):
            continue
        commands.append(" ".join(pending))
        pending.clear()

    invocations = []
    for command in commands:
        try:
            invocations.append(shlex.split(command))
        except ValueError:
            continue
    return invocations


def _option_value(argv: list[str], *options: str) -> str | None:
    for index, value in enumerate(argv[:-1]):
        if value in options:
            return argv[index + 1]
    return None


def test_maintenance_examples_reuse_the_token_get_cookie_and_header_values():
    from fastapi.openapi.utils import get_openapi

    from app.main import app

    text = RELEASE.read_text(encoding="utf-8")
    section = _section(text, "### Preparing the Maintenance Request", "### Maintenance Mode Best Practices")
    invocations = _curl_invocations("\n".join(_fenced_blocks(section)))
    paths = get_openapi(title=app.title, version=app.version, routes=app.routes)["paths"]
    csrf_paths = [
        path
        for path, methods in paths.items()
        if methods.get("get", {}).get("operationId", "").startswith("get_csrf_token_")
    ]
    assert len(csrf_paths) == 1

    token_gets = [
        argv for argv in invocations if any(arg.endswith(csrf_paths[0]) for arg in argv)
    ]
    assert len(token_gets) == 1, "maintenance examples must fetch the mounted CSRF endpoint once"
    cookie_jar = _option_value(token_gets[0], "-c", "--cookie-jar")
    assert cookie_jar == "$cookie_jar"

    assert re.search(r"(?m)^cookie_jar=\$\(mktemp\)$", section)
    assert re.search(r"(?m)^csrf_token=\$\(curl\b", section)
    assert '["csrf_token"]' in section

    posts = [
        argv
        for argv in invocations
        if _option_value(argv, "-X") == "POST"
    ]
    assert len(posts) == 2, "both maintenance state changes must use the fetched token pair"
    for argv in posts:
        assert _option_value(argv, "-b", "--cookie") == cookie_jar
        csrf_headers = [arg.split(":", 1)[1].strip() for arg in argv if arg.startswith("X-CSRF-Token:")]
        assert csrf_headers == ["$csrf_token"]


async def test_rejection_debug_detail_is_sanitized_before_logging(caplog):
    import app.services.email_service as email_service_module

    sender = "private-sender-debug@example.test"
    filename = "private-payroll-debug.bin"
    message = EmailMessage()
    message["Subject"] = "Runbook feedback [Vault755]"
    message["From"] = sender
    message.set_content("Attachment fixture.")
    message.add_attachment(
        b"fixture payload",
        maintype="application",
        subtype="octet-stream",
        filename=filename,
    )
    raw_email = message.as_bytes()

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
    service._validate_attachment = lambda _part: (
        False,
        "Disallowed MIME type: application/octet-stream\nforged log entry",
    )

    logger_name = email_service_module.logger.name
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        await service._process_email(FakeIMAP(), "755")

    details = [
        record
        for record in caplog.records
        if record.name == logger_name
        and record.levelno == logging.DEBUG
        and record.getMessage().startswith("Attachment rejection detail:")
    ]
    assert len(details) == 1
    assert "\n" not in details[0].getMessage()
    assert "forged log entry" in details[0].getMessage()
    assert sender not in details[0].getMessage()
    assert filename not in details[0].getMessage()


def test_successful_cold_backup_restarts_compose_after_archive_creation():
    guide = ADMIN.read_text(encoding="utf-8")
    backup = _section(guide, "**backup.sh", "**backup.ps1")
    lines = backup.splitlines()

    archive = next(
        index for index, line in enumerate(lines) if "tar -czf" in line
    )
    success_message = next(
        index for index, line in enumerate(lines) if "Backup complete:" in line
    )
    restart = next(
        (
            index
            for index, line in enumerate(lines[success_message + 1 :], success_message + 1)
            if re.search(r"^\s*docker compose up -d\s*$", line)
        ),
        None,
    )
    assert restart is not None, "successful backup must restart the Compose stack"
    assert archive < success_message < restart
    success_path = "\n".join(lines[success_message + 1 : restart + 1])
    assert re.search(r"(?m)^\s*cd\s+--\s+\"\$PROJECT_DIR\"\s*$", success_path), (
        "successful restart must restore the Compose project directory first"
    )
