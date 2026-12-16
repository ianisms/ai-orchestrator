"""An enrollment turn is a voice sample, not a request.

While an enrollment session is open for the device, nothing the person reads may reach
the model or the tools, and a failure to store the sample must still end in a spoken reply.
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

MODULES_ROOT = Path(__file__).resolve().parents[1] / "modules"
ORCH_ROOT = MODULES_ROOT / "orchestrator"
for _p in (ORCH_ROOT, MODULES_ROOT):
    while str(_p) in sys.path:
        sys.path.remove(str(_p))
    sys.path.insert(0, str(_p))

from orchestrator.core import utterance as utt  # noqa: E402
from orchestrator.core.history import ChatHistory  # noqa: E402
from orchestrator.core.turn import CancelToken  # noqa: E402


class _Session:
    session_id = "sess1"
    profile_id = "alice"
    status = "open"
    samples: list = []


class _Service:
    """Stands in for VoiceEnrollmentService."""

    def __init__(self, open_session=True, add_error: Exception | None = None):
        self.open_session = open_session
        self.add_error = add_error
        self.added = 0

    def open_for_device(self, device_id, device_jkt=""):
        return _Session() if self.open_session else None

    def add_sample(self, session_id, **kw):
        self.added += 1
        if self.add_error is not None:
            raise self.add_error
        return _Session(), "Thank you. Next: the second sentence.", True


class _Tools:
    async def call_tool(self, name, args, **_kw):
        return '{"embedding": [0.1, 0.2], "quality": {}}'


class _Settings:
    def __init__(self, real, **overrides):
        self.__dict__["_real"] = real
        self.__dict__["_o"] = overrides

    def __getattr__(self, name):
        if name in self._o:
            return self._o[name]
        return getattr(self._real, name)


def _runner(service):
    runner = utt.UtteranceRunner(
        stt=None, llm_base_url="http://llm", llm_model="m", tts_base_url="http://tts",
        logger=None, log_fn=lambda *a, **k: None, session_id="s", client_key="c",
        history=ChatHistory(token_budget=0),
    )
    runner.set_enrollment(service)
    return runner


def _patched():
    return (
        mock.patch.object(utt, "get_tools_client", lambda: _Tools()),
        mock.patch.object(utt, "settings", _Settings(utt.settings, VOICE_ENROLLMENT_ALLOW_UNBOUND_DEVICE=True)),
    )


class EnrollmentTurnTests(unittest.TestCase):
    def _think(self, service, llm_calls):
        """Run one final transcript through _think_and_speak with a prefetch already running."""
        events: list[tuple[str, dict]] = []

        async def send(kind, payload):
            events.append((kind, payload))

        async def go():
            runner = _runner(service)

            async def fake_collect(*a, **k):
                llm_calls.append(a)
                return "model reply", False, []

            runner._collect_llm = fake_collect
            started = asyncio.Event()

            async def prefetch():
                started.set()
                await asyncio.sleep(30)
                llm_calls.append("prefetch finished")
                return "prefetched reply"

            token = CancelToken(asyncio.Event())
            task = asyncio.create_task(prefetch())
            await started.wait()
            await runner._think_and_speak(
                "Switch off every light downstairs", send, CancelToken(asyncio.Event()), turn_id="t",
                prefetch_task=task, prefetch_text="Switch off every light downstairs",
                prefetch_cancel=token, no_tts=True, audio_ref=("s", "a"),
            )
            await asyncio.sleep(0)
            return task, token

        p1, p2 = _patched()
        with p1, p2:
            task, token = asyncio.run(go())
        return events, task, token

    def test_enrollment_turn_stops_the_prefetch(self):
        llm_calls: list = []
        events, task, token = self._think(_Service(), llm_calls)
        self.assertTrue(task.cancelled(), "the prefetch kept running during an enrollment turn")
        self.assertTrue(token.cancelled)
        self.assertEqual(llm_calls, [])
        replies = [p["text"] for k, p in events if k == "reply"]
        self.assertEqual(replies, ["Thank you. Next: the second sentence."])

    def test_store_failure_is_spoken_not_raised(self):
        for err in (OSError("read-only file system"), ValueError("could not convert string to float")):
            with self.subTest(err=err):
                events, _task, _token = self._think(_Service(add_error=err), [])
                replies = [p["text"] for k, p in events if k == "reply"]
                self.assertEqual(len(replies), 1)
                self.assertIn("could not save", replies[0])
                self.assertIn(("state", {"phase": "IDLE", "turn_id": "t"}), events)

    def _partial(self, service):
        started: list[str] = []

        async def go():
            runner = _runner(service)
            runner._start_prefetch = lambda state, text: started.append(text)
            state = utt._UtteranceState()
            await runner._prefetch_unless_enrolling(state, "switch off every")
            await runner._prefetch_unless_enrolling(state, "switch off every light")

        p1, p2 = _patched()
        with p1, p2:
            asyncio.run(go())
        return started

    def test_no_prefetch_on_partials_while_enrolling(self):
        self.assertEqual(self._partial(_Service(open_session=True)), [])

    def test_prefetch_on_partials_when_not_enrolling(self):
        self.assertEqual(self._partial(_Service(open_session=False)), ["switch off every", "switch off every light"])
        self.assertEqual(self._partial(None), ["switch off every", "switch off every light"])


if __name__ == "__main__":
    unittest.main()
