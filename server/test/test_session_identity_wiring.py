"""The session must hand the verified device and the enrollment service to each utterance runner.

server.py calls set_device and set_enrollment on the session object. Without these the first
Converse stream failed with AttributeError.
"""
import asyncio
import os
import sys
import unittest
from unittest import mock

MODULES_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "modules")
for _p in (os.path.join(MODULES_ROOT, "orchestrator"), MODULES_ROOT):
    while _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

from orchestrator.core import session as session_mod  # noqa: E402


class _Runner:
    made: list = []

    def __init__(self, **kw):
        self.device = None
        self.enrollment = "unset"
        _Runner.made.append(self)

    def set_device(self, device_id, device_jkt, expires_at):
        self.device = (device_id, device_jkt, expires_at)

    def set_enrollment(self, service):
        self.enrollment = service

    async def run(self, *a, **kw):
        return None


def _run_once(sess):
    done = asyncio.Event()
    done.set()
    asyncio.run(sess.run_session(
        asyncio.Queue(), lambda *_a, **_k: None, sample_rate_hz=16000, request_partials=False,
        language_code="en-US", eou_event=asyncio.Event(), client_done=done,
    ))


class SessionIdentityWiring(unittest.TestCase):
    def setUp(self):
        _Runner.made = []
        self.sess = session_mod.OrchestratorSession(
            stt=None, llm_base_url="", llm_model="", tts_base_url="",
            batch_max_chars=1, batch_max_ms=1, logger=mock.Mock(),
        )

    def test_device_and_enrollment_reach_the_runner(self):
        svc = object()
        self.sess.set_device("dev1", "thumb", 123.0)
        self.sess.set_enrollment(svc)
        with mock.patch.object(session_mod, "UtteranceRunner", _Runner):
            _run_once(self.sess)
        self.assertEqual(_Runner.made[0].device, ("dev1", "thumb", 123.0))
        self.assertIs(_Runner.made[0].enrollment, svc)

    def test_no_device_leaves_runner_unverified(self):
        self.sess.set_enrollment(None)
        with mock.patch.object(session_mod, "UtteranceRunner", _Runner):
            _run_once(self.sess)
        self.assertIsNone(_Runner.made[0].device)
        self.assertIsNone(_Runner.made[0].enrollment)


if __name__ == "__main__":
    unittest.main()
