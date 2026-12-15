"""A reply that is exactly one known tool name is a call with no arguments."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

MODULES_ROOT = Path(__file__).resolve().parents[1] / "modules"
ORCH_ROOT = MODULES_ROOT / "orchestrator"
for _p in (ORCH_ROOT, MODULES_ROOT):
    while str(_p) in sys.path:
        sys.path.remove(str(_p))
    sys.path.insert(0, str(_p))

from orchestrator.core import utterance as utt  # noqa: E402

ALLOWED = {"homeassistant__media_player_HassMediaNext", "current_time", "translate"}
NEXT = "homeassistant__media_player_HassMediaNext"


class BareToolNameTest(unittest.TestCase):
    def parse(self, text):
        return utt._tool_calls_from_content(text, ALLOWED)

    def test_bare_name_is_a_call_without_arguments(self):
        calls = self.parse(NEXT)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], NEXT)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {})

    def test_whitespace_and_case_are_tolerated(self):
        self.assertEqual(self.parse(f"  {NEXT.lower()}\n")[0]["function"]["name"], NEXT)

    def test_unknown_name_is_speech(self):
        self.assertEqual(self.parse("homeassistant__media_player_HassMediaSkip"), [])
        self.assertEqual(self.parse("current_timeArguments"), [])

    def test_name_inside_a_sentence_is_speech(self):
        self.assertEqual(self.parse(f"I will call {NEXT} now."), [])
        self.assertEqual(self.parse("[warm] It is time to translate that."), [])

    def test_other_forms_still_parse(self):
        self.assertEqual(self.parse('{"name": "current_time", "arguments": {}}')[0]["function"]["name"], "current_time")
        self.assertEqual(self.parse("[current_time]")[0]["function"]["name"], "current_time")
        self.assertEqual(self.parse("[calm] Hello there."), [])


if __name__ == "__main__":
    unittest.main()
