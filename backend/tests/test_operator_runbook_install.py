"""Behavioral contract checks for the native install and operator runbooks.

The commands in these documents are copied and run by operators, but most are
never exercised by the application test suite. These checks scope themselves
to the relevant procedural sections and validate command order and parser
behavior against synthetic data; they do not contact local services.
"""

import contextlib
import io
import json
import posixpath
import re
import shlex
import sys
from pathlib import Path, PurePosixPath

from packaging.specifiers import SpecifierSet
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "INSTALLATION.md"
NON_TECHNICAL = ROOT / "docs" / "non-technical-setup.md"
RELEASE = ROOT / "docs" / "release.md"
ADMIN = ROOT / "docs" / "admin-guide.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _section(text: str, heading: str, next_heading: str | None = None) -> str:
    """Return a heading-bounded section, allowing harmless heading edits."""
    start = re.search(rf"(?m)^#{{2,}}[ \t]+{re.escape(heading)}(?:[ \t]+.*)?$", text)
    assert start, f"runbook section not found: {heading}"
    tail = text[start.end() :]
    if next_heading:
        end = re.search(rf"(?m)^#{{2,}}[ \t]+{re.escape(next_heading)}(?:[ \t]+.*)?$", tail)
        if end:
            tail = tail[: end.start()]
    else:
        end = re.search(r"(?m)^#{2,4}\s+", tail)
        if end:
            tail = tail[: end.start()]
    return tail


def _fenced_blocks(text: str, languages: tuple[str, ...] = ("bash", "sh")) -> list[str]:
    langs = "|".join(re.escape(language) for language in languages)
    return re.findall(rf"```(?:{langs})\s*\n(.*?)```", text, re.S | re.I)


def _curl_invocations(block: str) -> list[list[str]]:
    """Read simple continued curl commands, including ``$(curl ...)``."""
    commands = []
    pending = []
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
    result = []
    for command in commands:
        command = command.replace("\\\n", " ").strip()
        try:
            result.append(shlex.split(command))
        except ValueError:
            continue
    return result


def test_native_local_service_opt_in_is_in_the_server_process_environment():
    text = _read(INSTALL)
    configuration = _section(text, "Backend Environment Variables (.env)")

    # It may be set in backend/.env (loaded by the native process), exported in
    # the shell, or scoped directly to uvicorn; pin the value without prescribing
    # one quoting or setup style.
    assert re.search(
        r"(?m)(?:export\s+)?ALLOW_LOCAL_SERVICES\s*=\s*1\b",
        configuration,
    ), "native server launch must opt into loopback/private service URLs in its process environment"


def test_maintenance_post_examples_reuse_auth_and_csrf_cookie_jar():
    from fastapi.openapi.utils import get_openapi

    from app.main import app

    section = _section(_read(RELEASE), "Maintenance Flag Usage", "Connection Test Guidance")
    invocations = _curl_invocations("\n".join(_fenced_blocks(section)))
    posts = [argv for argv in invocations if "-X" in argv and argv[argv.index("-X") + 1].upper() == "POST"]
    assert len(posts) >= 2, "maintenance enable/disable POST examples must both be present"
    for argv in posts:
        assert any("Authorization:" in arg and "Bearer" in arg for arg in argv), (
            "every maintenance POST must send its admin Authorization header"
        )
        assert any(arg == "-b" or arg.startswith("--cookie") for arg in argv), (
            "every CSRF-protected maintenance POST must send the token cookie jar"
        )
        assert any("X-CSRF-Token:" in arg for arg in argv), (
            "every maintenance POST must send the matching CSRF header"
        )
    gets = [argv for argv in invocations if "-X" not in argv]
    maintenance_gets = [argv for argv in gets if any("/api/admin/maintenance" in arg for arg in argv)]
    assert maintenance_gets and all(
        any("Authorization:" in arg and "Bearer" in arg for arg in argv)
        for argv in maintenance_gets
    ), "maintenance status GET must also send the admin Authorization header"
    paths = get_openapi(title=app.title, version=app.version, routes=app.routes)["paths"]
    token_paths = [
        path
        for path, methods in paths.items()
        if methods.get("get", {}).get("operationId", "").startswith("get_csrf_token_")
    ]
    assert len(token_paths) == 1, "the application must mount one CSRF token GET route"
    token_path = token_paths[0]
    token_gets = [argv for argv in gets if any(arg.endswith(token_path) for arg in argv)]
    assert token_gets and any(
        any(arg == "-c" or arg.startswith("--cookie-jar") for arg in argv)
        for argv in token_gets
    ), "the CSRF token GET must persist its cookie jar for the later POSTs"


def test_release_embedding_probe_reads_openai_embedding_and_rejects_bad_body():
    text = _read(RELEASE)
    section = _section(text, "2. Embedding Service Test", "3. LLM Chat Service Test")
    code = "\n".join(_fenced_blocks(section))
    parser = re.search(r"(?m)^\s*dim\s*=.*?python\d*\s+-c\s+(['\"])(.*?)\1", code, re.S)
    assert parser, "embedding probe must assign dim from a Python response parser"
    parser_code = parser.group(2)

    def run_documented_parser(body: str) -> str:
        output = io.StringIO()
        namespace = {"__name__": "__main__"}
        old_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO(body)
            with contextlib.redirect_stdout(output):
                exec(compile(parser_code, "<release embedding parser>", "exec"), namespace)
        finally:
            sys.stdin = old_stdin
        return output.getvalue()

    # Execute only the documented parser against synthetic payloads. This does
    # not run curl or contact an endpoint.
    good = {"data": [{"embedding": [0.125, -0.5, 1.0]}]}
    try:
        output = run_documented_parser(json.dumps(good))
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise AssertionError("the parser must support OpenAI data[0].embedding") from error
    assert "3" in output, "the parser must read data[0].embedding and report its dimension"
    try:
        run_documented_parser('{"unexpected": true}')
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
        pass
    except SystemExit as error:
        assert error.code not in (None, 0), "malformed response must exit nonzero"
    else:
        raise AssertionError("a malformed embedding response must fail instead of reporting success")


def test_documented_python_range_is_supported_but_excludes_314():
    text = _read(INSTALL)
    requirements = re.findall(r"(?im)^\|\s*Python\s*\|\s*([^|]+)", text)
    assert requirements, "installation prerequisites must declare the Python runtime range"
    requirement_text = " ".join(requirements).strip().strip("` ")
    range_match = re.search(
        r"(?<![\w.])(?:>=|>)\s*\d+(?:\.\d+){1,2}\s*,\s*<\s*\d+(?:\.\d+){1,2}",
        requirement_text,
    )
    assert range_match, "the Python prerequisite must document a parseable lower/upper range"
    supported = SpecifierSet(range_match.group(0).replace(" ", ""))
    assert Version("3.11.5") in supported
    assert Version("3.11.4") not in supported, (
        "the documented floor must be 3.11.5: the hash-pinned lockfile needs it (soupsieve 4.1.4)"
    )
    assert Version("3.13.99") in supported
    assert Version("3.14") not in supported, "the documented Python range must exclude 3.14+"


def test_nontechnical_prerequisites_disclose_default_gpu_requirement():
    text = _read(NON_TECHNICAL)
    prerequisites = _section(text, "What You Need Before Starting", "Step-by-Step Setup")
    assert re.search(r"(?i)required items", prerequisites)
    assert re.search(r"(?i)(?:NVIDIA|Nvidia).{0,100}(?:GPU|graphics card)|(?:GPU|graphics card).{0,100}(?:NVIDIA|Nvidia)", prerequisites, re.S), (
        "the nontechnical required-items checklist must state the NVIDIA GPU prerequisite for the default stack"
    )


def test_module_troubleshooting_installs_each_project_from_its_own_directory():
    text = _read(INSTALL)
    section = _section(text, 'Issue: "Module not found" errors', "Issue: \"Permission denied\"")
    blocks = _fenced_blocks(section)
    assert blocks, "module troubleshooting must include runnable commands"
    commands = [line.strip() for line in "\n".join(blocks).splitlines() if line.strip() and not line.lstrip().startswith("#")]
    cwd = PurePosixPath(".")
    backend_install_cwd = frontend_install_cwd = None
    for command in commands:
        try:
            argv = shlex.split(command)
        except ValueError:
            continue
        if len(argv) >= 2 and argv[0] == "cd":
            cwd = PurePosixPath(posixpath.normpath(str(cwd / argv[1])))
        elif argv and argv[0] == "pip" and any("requirements" in arg for arg in argv):
            backend_install_cwd = cwd
        elif argv and argv[0] == "npm" and "install" in argv:
            frontend_install_cwd = cwd
    assert backend_install_cwd is not None and frontend_install_cwd is not None, (
        "troubleshooting must reinstall backend and frontend dependencies"
    )
    assert backend_install_cwd == PurePosixPath("backend") and frontend_install_cwd == PurePosixPath("frontend"), (
        "the command sequence must install backend requirements in backend/ and frontend packages in frontend/"
    )


def test_nontechnical_compose_startup_is_after_repository_clone():
    text = _read(NON_TECHNICAL)
    clone_heading = re.search(r"(?im)^#{2,4}\s+Step\s+\d+\s*:\s*Get KnowledgeVault Files\s*$", text)
    assert clone_heading, "nontechnical setup must have a repository download/clone step"
    starts = list(re.finditer(r"(?m)^\s*docker\s+compose\s+up\b", text))
    assert starts, "nontechnical setup must document how to start the compose stack"
    assert all(start.start() > clone_heading.start() for start in starts), (
        "every compose startup instruction must follow downloading/cloning the project files"
    )


def test_release_log_parser_tolerates_plain_text_lines_among_json_records():
    for path in (RELEASE, ADMIN):
        text = _read(path)
        snippets = _fenced_blocks(text)
        pipelines = [
            block
            for block in snippets
            if re.search(r"docker\s+compose\s+logs[\s\S]*?\|[\s\S]*?\bjq\b", block)
        ]
        for block in pipelines:
            assert re.search(r"(?i)fromjson\s*\?", block) or re.search(r"(?i)try\s*fromjson", block), (
                f"every Docker-to-jq pipeline in {path.name} must tolerate plain-text lines"
            )
