"""Hot-reload behaviour of the orchestrator settings (config/settings.py).

Covers: a good file loads; a YAML syntax error or an invalid value during a reload
keeps the last good settings and logs one warning; the settings recover when the
file is fixed; a file caught in the middle of a save is not loaded; a bad file at
process start raises instead of running on code defaults; environment variables
still override the YAML.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# Three packages are named "tools": /ai/server/tools (old registry), modules/tools (the
# registry the orchestrator uses) and modules/orchestrator/tools (the MCP client). The
# orchestrator runs with modules/ ahead of modules/orchestrator on sys.path, so this file
# sets the same order whatever the working directory is. Import errors are raised: a test
# that cannot import must fail, not report "OK (skipped=N)".
MODULES_ROOT = Path(__file__).resolve().parents[1] / "modules"
ORCH_ROOT = MODULES_ROOT / "orchestrator"
for _p in (ORCH_ROOT, MODULES_ROOT):
    while str(_p) in sys.path:
        sys.path.remove(str(_p))
    sys.path.insert(0, str(_p))

# Imported the way the orchestrator imports it ("from config.settings import settings"),
# so the test does not pull in the rest of the orchestrator package.
from config import settings as settings_mod  # noqa: E402

IMPORT_ERROR = None  # the skipIf decorators below are now no-ops

LOGGER = "orchestrator.settings"

GOOD = """\
# comment
ORCH_TOOL_PARALLELISM: 8
LLM_HISTORY_TOKENS: 1024
ENABLE_STORED_HISTORY: true
log_level: "DEBUG"
TTS_GATE_DB: -80   # not an orchestrator setting; must be ignored
"""


@unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
class SettingsReloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.global_path = Path(tmp.name) / "config.yaml"
        self.component_path = Path(tmp.name) / "component.yaml"
        self._clock = 1_700_000_000_000_000_000

        # Only the two config paths and whatever a test sets: no setting may leak in
        # from the environment of the container the tests run in.
        env = {k: v for k, v in os.environ.items() if k not in settings_mod.Settings.model_fields}
        env["ORCH_CONFIG_PATH"] = str(self.global_path)
        env["ORCH_COMPONENT_CONFIG_PATH"] = str(self.component_path)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # No waiting for a save to finish, except in the tests that are about exactly that.
        settle = mock.patch.object(settings_mod, "_SETTLE_S", 0.0)
        settle.start()
        self.addCleanup(settle.stop)

    def _write(self, text: str, path: Path | None = None) -> None:
        """Write a config file and give it a new, strictly increasing mtime."""
        path = path or self.global_path
        path.write_text(text, encoding="utf-8")
        self._clock += 1_000_000_000
        os.utime(path, ns=(self._clock, self._clock))

    def _proxy(self):
        return settings_mod.SettingsProxy()

    # --- good file -------------------------------------------------------

    def test_good_file_loads(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        self.assertEqual(s.LLM_HISTORY_TOKENS, 1024)
        self.assertIs(s.ENABLE_STORED_HISTORY, True)
        self.assertEqual(s.LOG_LEVEL, "DEBUG")  # keys are case-insensitive
        self.assertEqual(s.ORCH_TOOL_TIMEOUT_S, 20.0)  # not in the file: code default
        self.assertFalse(hasattr(s, "TTS_GATE_DB"))  # unknown keys are ignored

    def test_valid_edit_is_picked_up_without_restart(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            self._write(GOOD.replace("ORCH_TOOL_PARALLELISM: 8", "ORCH_TOOL_PARALLELISM: 4"))
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 4)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("config reloaded", logs.output[0])

    def test_component_file_overrides_global_file(self):
        self._write(GOOD)
        self._write("ORCH_TOOL_PARALLELISM: 2\n", self.component_path)
        self.assertEqual(self._proxy().ORCH_TOOL_PARALLELISM, 2)

    # --- reload failures keep the last good settings --------------------

    def test_bad_yaml_keeps_last_good_and_warns_once(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)

        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self._write("ORCH_TOOL_PARALLELISM: 4\nLLM_HISTORY_TOKENS: [1024\n")
            for _ in range(5):
                self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
                self.assertEqual(s.LLM_HISTORY_TOKENS, 1024)
                self.assertIs(s.ENABLE_STORED_HISTORY, True)  # not reverted to the code default
        self.assertEqual(len(logs.records), 1, logs.output)
        self.assertIn(str(self.global_path), logs.output[0])
        self.assertIn("YAML syntax error", logs.output[0])
        self.assertIn("keeping the last good settings", logs.output[0])

    def test_invalid_value_keeps_last_good_for_the_whole_file(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            # One valid change and one invalid value: neither may be applied.
            self._write(GOOD.replace("ORCH_TOOL_PARALLELISM: 8", "ORCH_TOOL_PARALLELISM: 4")
                        .replace("LLM_HISTORY_TOKENS: 1024", "LLM_HISTORY_TOKENS: lots"))
            for _ in range(5):
                self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
                self.assertEqual(s.LLM_HISTORY_TOKENS, 1024)
        self.assertEqual(len(logs.records), 1, logs.output)
        self.assertIn("LLM_HISTORY_TOKENS", logs.output[0])
        self.assertIn(str(self.global_path), logs.output[0])

    def test_top_level_list_is_rejected(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self._write("- ORCH_TOOL_PARALLELISM: 4\n")
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        self.assertEqual(len(logs.records), 1, logs.output)

    def test_bad_component_file_keeps_last_good(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self._write("ORCH_TOOL_PARALLELISM: many\n", self.component_path)
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        self.assertIn(str(self.component_path), logs.output[0])

    def test_removed_file_keeps_last_good(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.global_path.unlink()
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
            self.assertIs(s.ENABLE_STORED_HISTORY, True)
        self.assertEqual(len(logs.records), 1, logs.output)
        self.assertIn("missing", logs.output[0])

    def test_emptied_file_keeps_last_good(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self._write("")  # what a reader sees when an editor has truncated the file but not yet written it
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
            self.assertIs(s.ENABLE_STORED_HISTORY, True)
        self.assertEqual(len(logs.records), 1, logs.output)

    # --- a save in progress is not acted on ------------------------------

    def test_file_modified_a_moment_ago_is_read_later(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with mock.patch.object(settings_mod, "_SETTLE_S", 3600.0):
            # Modified "just now": may be half-written, so it is neither loaded nor reported.
            self.global_path.write_text("ORCH_TOOL_PARALLELISM: [4\n", encoding="utf-8")
            with self.assertNoLogs(LOGGER, level="INFO"):
                self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
            self.global_path.write_text(GOOD.replace("ORCH_TOOL_PARALLELISM: 8", "ORCH_TOOL_PARALLELISM: 4"), encoding="utf-8")
            with self.assertNoLogs(LOGGER, level="INFO"):
                self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
            # Once the file has been left alone for long enough it is loaded.
            two_hours_ago = time.time_ns() - 7200 * 1_000_000_000
            os.utime(self.global_path, ns=(two_hours_ago, two_hours_ago))
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 4)

    def test_truncated_file_is_ignored_until_it_stays_empty(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with mock.patch.object(settings_mod, "_SETTLE_S", 3600.0):
            self._write("")  # an in-place save has truncated the file (old mtime, as a racing stat can report)
            with self.assertNoLogs(LOGGER, level="INFO"):
                for _ in range(3):
                    self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
            self._write(GOOD.replace("ORCH_TOOL_PARALLELISM: 8", "ORCH_TOOL_PARALLELISM: 4"))  # the save completes
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 4)

    def test_result_is_discarded_when_the_file_changes_during_the_read(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        final = GOOD.replace("ORCH_TOOL_PARALLELISM: 8", "ORCH_TOOL_PARALLELISM: 5")

        def racing_load(global_path, component_path):
            self._write(final)  # the editor finishes its save while the loader is busy
            return settings_mod.Settings()  # what a reader of the half-written file built: defaults only

        self._write(GOOD.replace("ORCH_TOOL_PARALLELISM: 8", "ORCH_TOOL_PARALLELISM: 4"))
        with mock.patch.object(settings_mod, "_load_settings", racing_load):
            with self.assertNoLogs(LOGGER, level="INFO"):
                self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)  # neither the defaults nor a warning
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 5)
        self.assertEqual(s.LLM_HISTORY_TOKENS, 1024)

    # --- recovery --------------------------------------------------------

    def test_recovers_when_the_file_is_fixed(self):
        self._write(GOOD)
        s = self._proxy()
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="WARNING"):
            self._write("ORCH_TOOL_PARALLELISM: [4\n")
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="WARNING"):
            self._write("ORCH_TOOL_PARALLELISM: none\n")  # still bad, in a different way
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            self._write(GOOD.replace("ORCH_TOOL_PARALLELISM: 8", "ORCH_TOOL_PARALLELISM: 4"))
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 4)
            self.assertEqual(s.LLM_HISTORY_TOKENS, 1024)
        self.assertIn("earlier error cleared", logs.output[0])

    # --- first start -----------------------------------------------------

    def test_bad_yaml_at_start_raises_instead_of_using_defaults(self):
        self._write("ORCH_TOOL_PARALLELISM: [8\n")
        s = self._proxy()
        for _ in range(2):
            with self.assertRaises(settings_mod.SettingsError) as ctx:
                s.ORCH_TOOL_PARALLELISM
            self.assertIn(str(self.global_path), str(ctx.exception))
            self.assertIn("YAML syntax error", str(ctx.exception))
        # Fixing the file is enough; no new process is needed.
        self._write(GOOD)
        self.assertEqual(s.ORCH_TOOL_PARALLELISM, 8)

    def test_invalid_value_at_start_names_key_and_file(self):
        self._write("ORCH_TOOL_PARALLELISM: many\n")
        with self.assertRaises(settings_mod.SettingsError) as ctx:
            self._proxy().LOG_LEVEL
        self.assertIn("ORCH_TOOL_PARALLELISM", str(ctx.exception))
        self.assertIn(str(self.global_path), str(ctx.exception))

    def test_invalid_environment_value_at_start_names_the_variable(self):
        self._write(GOOD)
        with mock.patch.dict(os.environ, {"ORCH_TOOL_PARALLELISM": "many"}):
            with self.assertRaises(settings_mod.SettingsError) as ctx:
                self._proxy().LOG_LEVEL
        self.assertIn("environment variable ORCH_TOOL_PARALLELISM", str(ctx.exception))

    def test_missing_files_at_start_use_defaults_and_warn(self):
        s = self._proxy()
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, settings_mod.Settings().ORCH_TOOL_PARALLELISM)
        self.assertIn(str(self.global_path), logs.output[0])
        self.assertIn("not found", logs.output[0])

    def test_syntax_error_message_does_not_quote_the_file(self):
        self._write('NTFY_TOKEN: "hunter2\nLOG_LEVEL: DEBUG\n')  # unterminated quote
        with self.assertRaises(settings_mod.SettingsError) as ctx:
            self._proxy().LOG_LEVEL
        self.assertNotIn("hunter2", str(ctx.exception))
        self.assertIn("line", str(ctx.exception))

    # --- environment precedence ------------------------------------------

    def test_environment_overrides_yaml(self):
        self._write(GOOD)
        with mock.patch.dict(os.environ, {"ORCH_TOOL_PARALLELISM": "3", "ENABLE_STORED_HISTORY": "false"}):
            s = self._proxy()
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 3)
            self.assertIs(s.ENABLE_STORED_HISTORY, False)
            self.assertEqual(s.LLM_HISTORY_TOKENS, 1024)  # no env override: YAML value
            # The override also survives a reload of the file.
            self._write(GOOD.replace("LLM_HISTORY_TOKENS: 1024", "LLM_HISTORY_TOKENS: 2048"))
            self.assertEqual(s.LLM_HISTORY_TOKENS, 2048)
            self.assertEqual(s.ORCH_TOOL_PARALLELISM, 3)
            self.assertIs(s.ENABLE_STORED_HISTORY, False)

    def test_without_environment_override_yaml_decides_stored_history(self):
        self._write(GOOD)
        self.assertIs(self._proxy().ENABLE_STORED_HISTORY, True)


if __name__ == "__main__":
    unittest.main()
