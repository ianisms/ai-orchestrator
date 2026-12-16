"""Tool-loop behaviour of UtteranceRunner._collect_llm_with_tools.

Covers the two-call tool turn (ORCH_TOOL_DIRECT_ANSWER), its fallbacks to the
synthesis call, and the rule that no system message is added after the first
message (Qwen chat templates reject that).
"""
from __future__ import annotations

import asyncio
import json
import sys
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

from orchestrator.core import utterance as utt  # noqa: E402
from orchestrator.core.history import ChatHistory  # noqa: E402
from orchestrator.core.turn import CancelToken  # noqa: E402

IMPORT_ERROR = None  # the skipIf decorators below are now no-ops


def _tool(name: str, props: dict | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": name,
                                             "parameters": {"type": "object", "properties": props or {}}}}


TOOLS = [_tool("current_time"), _tool("local_places_search", {"query": {"type": "string"}}),
         _tool("skip_song")]


class _FakeTools:
    def __init__(self, results: dict[str, str]):
        self.results = results
        self.calls: list[tuple[str, dict]] = []
        self.retry_flags: dict[str, bool] = {}

    async def call_tool(self, name, args, *, retry_on_timeout=False):
        self.calls.append((name, dict(args or {})))
        self.retry_flags[name] = retry_on_timeout
        return self.results.get(name, "ok")


class _Settings:
    """Real settings with a few overrides."""

    def __init__(self, real, **overrides):
        self.__dict__["_real"] = real
        self.__dict__["_o"] = overrides

    def __getattr__(self, name):
        if name in self._o:
            return self._o[name]
        return getattr(self._real, name)


@unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
class ToolLoopTests(unittest.TestCase):
    def _run(self, replies, *, tool_results=None, direct=True, audio_ref=None):
        """Drive one tool turn. `replies` are the model's successive outputs."""
        requests: list[dict] = []
        queue = list(replies)

        async def fake_stream(base_url, model, user_text, cancel, **kw):
            requests.append({"messages": [dict(m) for m in kw.get("messages") or []],
                             "tools": kw.get("tools"), "temperature": kw.get("temperature")})
            out = queue.pop(0) if queue else ""
            if out:
                yield out

        fake_tools = _FakeTools(tool_results or {})
        runner = utt.UtteranceRunner(
            stt=None, llm_base_url="http://llm", llm_model="m", tts_base_url="http://tts",
            logger=None, log_fn=lambda *a, **k: None, session_id="s", client_key="c",
            history=ChatHistory(token_budget=0),
        )
        messages = [{"role": "user", "content": "hello"}]
        with mock.patch.object(utt, "stream_chat_completions", fake_stream), \
                mock.patch.object(utt, "get_tools_client", lambda: fake_tools), \
                mock.patch.object(utt, "settings", _Settings(utt.settings, ORCH_TOOL_DIRECT_ANSWER=direct, VOICE_GATE_MODE="off")):
            text, stored = asyncio.run(runner._collect_llm_with_tools(
                messages, TOOLS, user_text="hello", cancel=CancelToken(asyncio.Event()), turn_id="t", audio_ref=audio_ref))
        return text, stored, requests, fake_tools

    @staticmethod
    def _call(name, **args):
        return json.dumps({"name": name, "arguments": args})

    def _assert_no_late_system(self, requests):
        for req in requests:
            for i, msg in enumerate(req["messages"]):
                if i > 0:
                    self.assertNotEqual(msg.get("role"), "system", f"system message at index {i}")

    def test_only_read_tools_may_be_repeated_after_a_timeout(self):
        """A timed-out write may already have run: the tool loop must not ask for a repeat."""
        _text, _stored, _requests, tools = self._run(
            [self._call("current_time"), self._call("skip_song"), "Done."], direct=False)
        self.assertEqual(tools.retry_flags, {"current_time": True, "skip_song": False})

    def test_no_tool_reply_is_returned_after_one_call(self):
        text, stored, requests, tools = self._run(["[warm] Hi there."])
        self.assertEqual(text, "[warm] Hi there.")
        self.assertEqual(len(requests), 1)
        self.assertEqual(stored, [])
        self.assertEqual(tools.calls, [])

    def test_tool_turn_takes_two_calls_and_speaks_the_second_reply(self):
        text, stored, requests, tools = self._run(
            [self._call("current_time"), "[neutral] It is 3:07 PM."],
            tool_results={"current_time": "The current time is: 15:07 EST"})
        self.assertEqual(text, "[neutral] It is 3:07 PM.")
        self.assertEqual(len(requests), 2)
        self.assertEqual(tools.calls, [("current_time", {})])
        self.assertIsNotNone(requests[1]["tools"])  # the answer call still carries the tools
        self.assertEqual([m["role"] for m in stored], ["assistant", "tool"])
        self._assert_no_late_system(requests)

    def test_switch_off_restores_the_synthesis_call(self):
        text, _stored, requests, _tools = self._run(
            [self._call("current_time"), "[neutral] It is 3:07 PM.", "It is 3:07 PM."],
            tool_results={"current_time": "The current time is: 15:07 EST"}, direct=False)
        self.assertEqual(text, "It is 3:07 PM.")
        self.assertEqual(len(requests), 3)
        self.assertIsNone(requests[2]["tools"])
        last = requests[2]["messages"][-1]
        self.assertEqual(last["role"], "user")
        self.assertIn("ignore all style and persona guidance", last["content"])
        self.assertIn("Normalized tool output:", last["content"])
        self._assert_no_late_system(requests)

    def test_local_places_keep_the_synthesis_call_and_format_rule(self):
        text, _stored, requests, _tools = self._run(
            [self._call("local_places_search", query="pizza"), "[warm] Try Luigi's.",
             "Luigi's on Main Street in Springfield."],
            tool_results={"local_places_search": "Luigi's, 12 Main Street, Springfield"})
        self.assertEqual(len(requests), 3)
        self.assertIn("<place name> on <street name> in <city name>", requests[2]["messages"][-1]["content"])
        self.assertTrue(text)
        self._assert_no_late_system(requests)

    def test_tool_syntax_reply_is_not_spoken(self):
        bad = '{"name": "not_a_real_tool", "arguments": {}}'
        text, _stored, requests, _tools = self._run(
            [self._call("current_time"), bad, "It is 3:07 PM."],
            tool_results={"current_time": "The current time is: 15:07 EST"})
        self.assertEqual(text, "It is 3:07 PM.")
        self.assertEqual(len(requests), 3)

    def test_rounds_exhausted_falls_back_to_synthesis(self):
        text, _stored, requests, tools = self._run(
            [self._call("skip_song")] * 3 + ["Skipped."], tool_results={"skip_song": "ok"})
        self.assertEqual(text, "Skipped.")
        self.assertEqual(len(requests), 4)
        self.assertEqual(len(tools.calls), 3)
        self._assert_no_late_system(requests)

    def test_bracketed_tool_name_is_treated_as_a_call(self):
        text, _stored, requests, tools = self._run(
            ["[current_time]", "[neutral] It is 3:07 PM."],
            tool_results={"current_time": "The current time is: 15:07 EST"})
        self.assertEqual(tools.calls, [("current_time", {})])
        self.assertEqual(text, "[neutral] It is 3:07 PM.")

    def test_looks_like_tool_syntax(self):
        self.assertTrue(utt._looks_like_tool_syntax('{"name": "x"}'))
        self.assertTrue(utt._looks_like_tool_syntax('Sure. <tool_call>{"name": "x"}</tool_call>'))
        self.assertFalse(utt._looks_like_tool_syntax("[warm] The lights are on. [pause:200]"))
        self.assertFalse(utt._looks_like_tool_syntax(""))


@unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
class AudioRefPlacementTests(unittest.TestCase):
    def test_audio_ref_rides_on_the_user_message(self):
        seen: dict = {}

        async def fake_with_tools(self, messages, tools, **kw):
            seen["messages"] = [dict(m) for m in messages]
            return "ok", []

        history = ChatHistory(token_budget=0)
        runner = utt.UtteranceRunner(
            stt=None, llm_base_url="http://llm", llm_model="m", tts_base_url="http://tts",
            logger=None, log_fn=lambda *a, **k: None, session_id="s", client_key="c", history=history,
        )
        with mock.patch.object(utt, "list_tools", lambda: TOOLS), \
                mock.patch.object(utt.UtteranceRunner, "_collect_llm_with_tools", fake_with_tools):
            asyncio.run(runner._collect_llm("what time is it", CancelToken(asyncio.Event()), audio_ref=("sess", "aud1")))
        msgs = seen["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user"])
        self.assertTrue(msgs[0]["content"].startswith("[AUDIO_REF session_id=sess audio_id=aud1]\n"))
        self.assertTrue(msgs[0]["content"].endswith("what time is it"))
        self.assertEqual(history.snapshot(), [])  # history is untouched by the reference


if __name__ == "__main__":
    unittest.main()
