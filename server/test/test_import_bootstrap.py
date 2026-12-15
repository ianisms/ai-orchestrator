"""The orchestrator test files must run from any working directory, and must fail when they
cannot import the code under test.

They used to report "OK (skipped=N)" from every directory except modules/orchestrator: the
path set-up put modules/orchestrator first, so "tools" resolved to the MCP client package
(modules/orchestrator/tools) and "from tools.registry import ..." failed. The import error
was caught and turned into a skip.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
SERVER_ROOT = TEST_DIR.parent
FILES = (
    "test_orchestrator_improvements.py",
    "test_tool_loop.py",
    "test_settings_reload.py",
    "test_settings_tts_expand.py",
)
WORKING_DIRS = (
    Path("/"),
    SERVER_ROOT,
    SERVER_ROOT / "modules",
    SERVER_ROOT / "modules" / "orchestrator",
    TEST_DIR,
)


def _discover(test_dir: Path, pattern: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(test_dir), "-p", pattern],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
    )


class ImportBootstrapTests(unittest.TestCase):
    def test_nothing_is_skipped_from_any_working_directory(self) -> None:
        for name in FILES:
            for cwd in WORKING_DIRS:
                with self.subTest(file=name, cwd=str(cwd)):
                    result = _discover(TEST_DIR, name, cwd)
                    output = result.stdout + result.stderr
                    self.assertNotIn("skipped", output, output[-600:])
                    self.assertNotIn("Ran 0 tests", output, output[-600:])
                    self.assertNotIn("ModuleNotFoundError", output, output[-600:])

    def test_a_failed_import_is_an_error_not_a_skip(self) -> None:
        # A copy of the test files with no modules/ directory next to it: nothing can import.
        with tempfile.TemporaryDirectory() as tmp:
            lonely = Path(tmp) / "test"
            lonely.mkdir()
            for name in FILES:
                shutil.copy(TEST_DIR / name, lonely / name)
            for name in FILES:
                with self.subTest(file=name):
                    result = _discover(lonely, name, Path(tmp))
                    output = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0, output[-600:])
                    self.assertNotIn("skipped", output, output[-600:])


if __name__ == "__main__":
    unittest.main()
