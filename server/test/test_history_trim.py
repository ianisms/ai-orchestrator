"""Trimming rule of ChatHistory (modules/orchestrator/core/history.py).

The rule walks back from the newest message and stops at the first one that does not fit,
then drops leading non-user messages. A single turn with two 3000-character tool results
(ORCH_TOOL_RESULT_MAX_CHARS) is estimated at about 1,600 tokens, over the 1024 budget, so the
walk stopped inside the turn and the whole history became empty: the follow-up turn had no
context at all.
"""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_HISTORY_PATH = Path(__file__).resolve().parents[1] / "modules" / "orchestrator" / "core" / "history.py"
_spec = importlib.util.spec_from_file_location("orch_history_under_test", _HISTORY_PATH)
_history = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_history)
ChatHistory = _history.ChatHistory

BUDGET = 1024  # LLM_HISTORY_TOKENS in config/config.yaml
TOOL_RESULT = "x" * 3000  # ORCH_TOOL_RESULT_MAX_CHARS


def _call(name: str) -> dict:
    return {"role": "assistant", "content": '{"name": "%s", "arguments": {}}' % name}


def _result(text: str = TOOL_RESULT) -> dict:
    return {"role": "tool", "tool_call_id": "", "content": text}


class HistoryTrimTests(unittest.TestCase):
    def test_turn_with_two_large_tool_results_keeps_question_and_answer(self) -> None:
        history = ChatHistory(BUDGET)
        history.add_tool_turn(
            "Are all the doors locked?",
            [_call("get_live_context"), _result(), _call("get_live_context"), _result()],
            "No. The kitchen door is unlocked.",
        )
        messages = history.build_messages("Lock it.")
        self.assertEqual(
            [(m["role"], m["content"]) for m in messages],
            [
                ("user", "Are all the doors locked?"),
                ("assistant", "No. The kitchen door is unlocked."),
                ("user", "Lock it."),
            ],
        )

    def test_restored_oversized_turn_keeps_question_and_answer(self) -> None:
        history = ChatHistory(BUDGET)
        history.set_messages(
            [
                {"role": "user", "content": "What's on my list?"},
                _call("todo_get_items"),
                _result(),
                _call("todo_get_items"),
                _result(),
                {"role": "assistant", "content": "Milk and eggs."},
            ]
        )
        self.assertEqual([m["role"] for m in history.snapshot()], ["user", "assistant"])

    def test_turn_that_fits_is_kept_whole(self) -> None:
        history = ChatHistory(BUDGET)
        history.add_tool_turn("What time is it?", [_call("current_time"), _result("16:29 EST")], "It's 4:29 PM.")
        self.assertEqual([m["role"] for m in history.snapshot()], ["user", "assistant", "tool", "assistant"])

    def test_older_turns_are_dropped_from_the_oldest_end(self) -> None:
        history = ChatHistory(BUDGET)
        history.add_turn("first question", "a" * 2000)
        history.add_turn("second question", "b" * 2000)
        history.add_turn("third question", "short answer")
        contents = [m["content"] for m in history.snapshot()]
        self.assertNotIn("first question", contents)
        self.assertEqual(history.snapshot()[0]["role"], "user")
        self.assertEqual(contents[-2:], ["third question", "short answer"])

    def test_history_never_starts_with_a_tool_or_assistant_message(self) -> None:
        history = ChatHistory(BUDGET)
        history.add_tool_turn("q1", [_call("t"), _result("r" * 2800)], "a1")
        history.add_tool_turn("q2", [_call("t"), _result("r" * 2800)], "a2")
        self.assertEqual(history.snapshot()[0], {"role": "user", "content": "q2"})

    def test_nothing_is_kept_when_even_the_question_and_answer_do_not_fit(self) -> None:
        history = ChatHistory(16)
        history.add_turn("a question that is longer than the whole budget " * 4, "an answer")
        self.assertEqual(history.snapshot(), [])

    def test_zero_budget_sends_only_the_new_user_message(self) -> None:
        history = ChatHistory(0)
        history.add_turn("q", "a")
        self.assertEqual(history.build_messages("new"), [{"role": "user", "content": "new"}])


if __name__ == "__main__":
    unittest.main()
