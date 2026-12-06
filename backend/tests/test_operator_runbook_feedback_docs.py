"""Regression checks for operator-runbook review feedback."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _section(text: str, heading: str, next_heading: str) -> str:
    start = text.index(heading)
    end = text.index(next_heading, start)
    return text[start:end]


def test_python_table_checker_catches_a_single_incorrect_lower_bound(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import check_installation_doc as installation_check

    table_cell = "| Python | >=3.12 | Backend runtime |"

    assert installation_check.PYTHON_TABLE_RE.search(table_cell)
    findings = installation_check.python_version_findings(table_cell)

    assert findings
    assert "3.12" in findings[0]


def test_email_runbook_uses_the_safe_info_categories():
    email_guide = _read("docs/email-ingestion.md")
    verification = _section(
        email_guide,
        "### Step 6: Verify Email Delivery",
        "### Common MailEnable Issues",
    )
    troubleshooting = _section(
        email_guide,
        "#### Issue 2: Attachments Not Being Processed",
        "#### Issue 3:",
    )
    example = _section(
        email_guide,
        "### Example 7: Unsupported File Type (Skipped)",
        "### Example 8:",
    )

    assert "Look for the INFO message `Processed 1 attachment(s) from email`." in verification
    assert "Skipping attachment" not in verification
    assert "Skipping attachment: disallowed_mime_type" in troubleshooting
    assert "Skipping attachment: file_too_large" in troubleshooting
    assert "Processed 1 attachment(s) from email (sender_len=16)" in example
    assert '"Disallowed MIME type: image/jpeg"' not in example
    assert "Skipping attachment: disallowed_mime_type" in example


def test_nontechnical_guide_shows_the_cpu_start_command_in_both_places():
    guide = _read("docs/non-technical-setup.md")
    cpu_command = (
        "docker compose -f docker-compose.yml -f docker-compose.cpu.yml up -d --build"
    )
    step = _section(guide, "### Step 6: Start KnowledgeVault", "### Step 7:")
    quick_reference = _section(
        guide,
        "## Quick Reference Card",
        "### Important URLs",
    )

    assert cpu_command in step
    assert cpu_command in quick_reference
    assert "Docker Compose v2.19 or newer" in step
    assert "Docker Compose v2.19 or newer" in quick_reference


def test_installation_guide_documents_process_environment_precedence():
    guide = _read("INSTALLATION.md")
    configuration = _section(
        guide,
        "### Backend Environment Variables (.env)",
        "### Frontend Environment Variables",
    )

    assert "process environment value takes precedence" in " ".join(
        configuration.split()
    )
