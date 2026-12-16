"""Profile file writes of the speaker_identity tool (tools_server/tools/speaker_identity).

The orchestrator's enrollment service and the admin scripts write the same file. The tool
must change it as one locked read-modify-write, on a fresh read, and write it atomically.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

TOOLS_SERVER = Path(__file__).resolve().parents[1] / "tools_server"
MODULE_PATH = TOOLS_SERVER / "tools" / "speaker_identity" / "speaker_identity.py"


def _load_module():
    if str(TOOLS_SERVER) not in sys.path:
        sys.path.insert(0, str(TOOLS_SERVER))
    spec = importlib.util.spec_from_file_location("speaker_identity_under_test", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SpeakerIdentityStateTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "speaker_identity.json"
        self.path.write_text(json.dumps({"profiles": {"alice": {"samples": [[1.0]]}}}), encoding="utf-8")

    def tearDown(self):
        self._dir.cleanup()

    def _profiles(self):
        return json.loads(self.path.read_text(encoding="utf-8"))["profiles"]

    def test_update_reads_the_file_again_and_keeps_other_profiles(self):
        # Another writer added bob after this call started.
        self.path.write_text(json.dumps({"profiles": {"alice": {"samples": [[1.0]]}, "bob": {"samples": [[2.0]]}}}),
                             encoding="utf-8")
        self.mod._update_profiles(self.path, lambda stored: stored.pop("alice", None))
        self.assertEqual(self._profiles(), {"bob": {"samples": [[2.0]]}})

    def test_update_waits_for_the_shared_lock(self):
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        done = threading.Event()
        with open(lock_path, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)   # the enrollment service is mid-write
            t = threading.Thread(target=lambda: (self.mod._update_profiles(self.path, lambda s: s.clear()), done.set()))
            t.start()
            self.assertFalse(done.wait(0.3), "the tool wrote the profile file without the lock")
            self.assertIn("alice", self._profiles())
            fcntl.flock(fh, fcntl.LOCK_UN)
        t.join(5)
        self.assertTrue(done.is_set())
        self.assertEqual(self._profiles(), {})

    def test_save_leaves_no_temporary_file(self):
        self.mod._save_state(self.path, {"profiles": {}})
        self.assertEqual([p.name for p in Path(self._dir.name).iterdir()], ["speaker_identity.json"])


if __name__ == "__main__":
    unittest.main()
