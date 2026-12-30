"""Offline contract tests; no GitHub credentials or Docker required."""

import os
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class RuntimePairTests(unittest.TestCase):
    def test_companion_present(self):
        workflow = (
            Path(__file__).resolve().parents[2]
            / ".github/workflows/windows-container-ci.yml"
        )
        self.assertIn("\n  backend-linux-pair:\n", workflow.read_text(encoding="utf-8"))

        checker = runpy.run_path(
            workflow.parents[2] / "scripts/check_runtime_contract.py"
        )
        validate = checker["check_ci_versions"]
        with tempfile.TemporaryDirectory() as temp:
            validate.__globals__["ROOT"] = Path(temp)
            folder = Path(temp) / ".github/workflows"
            folder.mkdir(parents=True)
            (folder / "ci.yml").touch()
            text = workflow.read_text(encoding="utf-8")
            pin = 'python-version: "3.11.9"'
            self.assertEqual(text.count(pin), 1)
            for replacement in (
                pin,
                "",
                "python-version: 3.11.18 # drift",
                "python-version: ${{ matrix.python }}",
                pin + "\n          " + pin,
            ):
                (folder / workflow.name).write_text(
                    text.replace(pin, replacement), encoding="utf-8"
                )
                failures = []
                validate(failures)
                self.assertEqual(bool(failures), replacement != pin, replacement)

    def test_comparator(self):

        workflow = (
            Path(__file__).resolve().parents[2]
            / ".github/workflows/windows-container-ci.yml"
        )
        block = (
            workflow.read_text(encoding="utf-8")
            .split("\n  backend-runtime-pair:\n")[1]
            .split("\n  frontend:")[0]
        )
        script = block.split("run: |\n")[1]
        sha = "a" * 40
        good = f"3.11.9:{sha}:100:1:" + "b" * 64
        candidates = [os.environ.get("GIT_BASH_PATH")]
        if os.name == "nt":
            candidates.extend(
                [
                    r"C:\Program Files\Git\bin\bash.exe",
                    r"C:\Program Files\Git\usr\bin\bash.exe",
                    r"C:\Program Files (x86)\Git\bin\bash.exe",
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\bin\bash.exe"),
                ]
            )
        candidates.append(shutil.which("bash"))
        for bash in candidates:
            if not bash or not Path(bash).is_file() or "system32" in bash.lower():
                continue
            try:
                probe = subprocess.run(
                    [bash, "--noprofile", "--norc", "-c", 'test -n "$BASH_VERSION"'],
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if probe.returncode == 0:
                break
        else:
            self.fail(
                "A working Bash is required; set GIT_BASH_PATH to Git for Windows Bash"
            )
        env = {
            **{
                k: os.environ[k]
                for k in ("SystemRoot", "PATH", "TEMP", "TMP")
                if k in os.environ
            },
            "WINDOWS": good,
            "LINUX": good,
            "WINDOWS_RESULT": "success",
            "LINUX_RESULT": "success",
            "GITHUB_SHA": sha,
            "GITHUB_RUN_ID": "100",
            "GITHUB_RUN_ATTEMPT": "1",
        }
        subprocess.run([bash, "-eo", "pipefail", "-c", script], env=env, check=True)
        for changes in [
            {"WINDOWS_RESULT": "skipped"},
            {"LINUX_RESULT": "failure"},
            {"GITHUB_SHA": "c" * 40},
            {"GITHUB_RUN_ID": "101"},
            {"GITHUB_RUN_ATTEMPT": "2"},
            {"WINDOWS": "", "LINUX": ""},
            {"LINUX": good[:-1] + "c"},
            {"WINDOWS": good[:-1], "LINUX": good[:-1]},
            {
                "WINDOWS": good.replace("3.11.9", "3.11.18"),
                "LINUX": good.replace("3.11.9", "3.11.18"),
            },
        ]:
            with self.subTest(changes=changes):
                result = subprocess.run(
                    [bash, "-eo", "pipefail", "-c", script],
                    env=env | changes,
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)

    def test_runtime_and_inventory(self):
        path = (
            Path(__file__).resolve().parents[2]
            / "scripts/ci/windows-container/runtime_pair.py"
        )
        inventory = runpy.run_path(str(path))["inventory"]

        banner = (
            "platform linux -- Python 3.11.9, pytest-9.2.0, pluggy-1.7.0 -- /bin/python"
        )
        row = "[gw0] [100%] PASSED tests/test_a.py::test_b"
        self.assertEqual(
            inventory("linux", [banner, row], floor=1), ["tests/test_a.py::test_b"]
        )
        warned = (
            row
            + " /opt/hostedtoolcache/Python/3.11.9/x64/lib/python3.11/"
            "site-packages/_pytest/unraisableexception.py:63: "
            "PytestUnraisableExceptionWarning: Exception ignored in: "
            "<coroutine object AsyncMockMixin._execute_mock_call at 0x7f3cb4b50140>"
        )
        self.assertEqual(
            inventory("linux", [banner, warned], floor=1), ["tests/test_a.py::test_b"]
        )
        spaced = (
            "[gw1] [ 50%] PASSED tests/test_b.py::"
            "test_c[Dear Jordan, the approver is Avery Chen]"
        )
        self.assertEqual(
            inventory("linux", [banner, spaced], floor=1),
            ["tests/test_b.py::test_c[Dear Jordan, the approver is Avery Chen]"],
        )
        for lines in (
            [row],
            [banner, banner, row],
            [banner.replace("3.11.9", "3.11.18"), row],
            [banner.replace("linux", "win32"), row],
            [banner, row, row],
            [banner],
            [banner, row.replace("PASSED", "FAILED")],
        ):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                inventory("linux", lines, floor=1)
        with self.assertRaises(ValueError):
            inventory("linux", [banner, row])


if __name__ == "__main__":
    unittest.main()
