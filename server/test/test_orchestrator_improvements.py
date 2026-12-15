from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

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

from orchestrator.core.utterance import _normalize_tool_output  # noqa: E402
from orchestrator.core import metrics  # noqa: E402
from aiserver import server as orch_server  # noqa: E402

IMPORT_ERROR = None  # the skipIf decorators below are now no-ops


class _DummyLog:
    def info(self, *_args, **_kwargs):
        return None


class _SettingsOverride:
    """The real settings with a few values replaced."""

    def __init__(self, real, **overrides):
        self.__dict__['_real'] = real
        self.__dict__['_overrides'] = overrides

    def __getattr__(self, name):
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._real, name)


class OrchestratorImprovementsTests(unittest.TestCase):
    @unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
    def test_normalize_tool_output(self) -> None:
        normalized, text = _normalize_tool_output('weather', 'Tool error: boom')
        self.assertEqual(normalized['tool'], 'weather')
        self.assertEqual(normalized['status'], 'error')
        self.assertIn('status=error', text)

    @unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
    def test_self_check_payload_shape(self) -> None:
        payload = orch_server._build_self_check_payload(tools_connected=True)
        self.assertEqual(payload['status'], 'ok')
        self.assertIn('config', payload)
        self.assertIn('sessions', payload)
        self.assertTrue(payload['tools_connected'])

    @unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
    def test_metrics_helpers_callable(self) -> None:
        metrics.inc_barge_in_interrupts('audio')
        metrics.inc_turn_watchdog_timeouts('total')
        metrics.inc_session_evictions('ttl', 2)
        metrics.set_queue_depth('out_q', 3)
        metrics.inc_queue_drops('out_q', 1)
        metrics.record_tool_output('ok', 128)
        metrics.inc_turn_outcome('ok')
        metrics.set_sessions_active(4)
        metrics.inc_sessions_created(1)
        metrics.inc_sessions_destroyed('ttl', 1)
        metrics.observe_barge_in_to_audio_last_seconds(0.12)

    @unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
    def test_session_eviction_ttl(self) -> None:
        # Settings are a snapshot: environment variables are read when the config is loaded
        # or reloaded, not on every access. Setting os.environ here only worked when this
        # test happened to be the first one to read a setting, so override the settings.
        from unittest import mock

        prev_hist = dict(orch_server._SESSION_HISTORIES)
        prev_seen = dict(orch_server._SESSION_LAST_SEEN)
        overrides = _SettingsOverride(orch_server.settings, ORCH_SESSION_TTL_S=1.0, ORCH_SESSION_MAX=1000)
        try:
            orch_server._SESSION_HISTORIES.clear()
            orch_server._SESSION_LAST_SEEN.clear()

            orch_server._SESSION_HISTORIES['s1'] = object()  # type: ignore[assignment]
            orch_server._SESSION_LAST_SEEN['s1'] = time.time() - 10.0
            orch_server._SESSION_HISTORIES['s2'] = object()  # type: ignore[assignment]
            orch_server._SESSION_LAST_SEEN['s2'] = time.time()
            with mock.patch.object(orch_server, 'settings', overrides):
                orch_server._evict_sessions(_DummyLog())

            self.assertNotIn('s1', orch_server._SESSION_HISTORIES)
            self.assertNotIn('s1', orch_server._SESSION_LAST_SEEN)
            self.assertIn('s2', orch_server._SESSION_HISTORIES)
        finally:
            orch_server._SESSION_HISTORIES.clear()
            orch_server._SESSION_HISTORIES.update(prev_hist)
            orch_server._SESSION_LAST_SEEN.clear()
            orch_server._SESSION_LAST_SEEN.update(prev_seen)

    @unittest.skipIf(IMPORT_ERROR is not None, f"missing runtime deps: {IMPORT_ERROR!r}")
    def test_session_eviction_survives_store_delete_error(self) -> None:
        class _BrokenStore:
            def delete(self, _session_id):
                raise RuntimeError('database is locked')

        warnings: list[str] = []

        class _Log(_DummyLog):
            def warning(self, msg, *args, **_kwargs):
                warnings.append(msg % args if args else msg)

        from unittest import mock

        prev_hist = dict(orch_server._SESSION_HISTORIES)
        prev_seen = dict(orch_server._SESSION_LAST_SEEN)
        overrides = _SettingsOverride(orch_server.settings, ORCH_SESSION_TTL_S=1.0, ORCH_SESSION_MAX=1000)
        try:
            orch_server._SESSION_HISTORIES.clear()
            orch_server._SESSION_LAST_SEEN.clear()
            orch_server._SESSION_HISTORIES['s1'] = object()  # type: ignore[assignment]
            orch_server._SESSION_LAST_SEEN['s1'] = time.time() - 10.0
            with mock.patch.object(orch_server, 'settings', overrides), \
                    mock.patch.object(orch_server, '_HISTORY_STORE', _BrokenStore()):
                orch_server._evict_sessions(_Log())

            self.assertNotIn('s1', orch_server._SESSION_HISTORIES)
            self.assertTrue(any('history delete failed' in line for line in warnings), warnings)
        finally:
            orch_server._SESSION_HISTORIES.clear()
            orch_server._SESSION_HISTORIES.update(prev_hist)
            orch_server._SESSION_LAST_SEEN.clear()
            orch_server._SESSION_LAST_SEEN.update(prev_seen)


if __name__ == '__main__':
    unittest.main()
