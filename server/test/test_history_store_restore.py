"""Restoring stored history (modules/orchestrator/core/history_store.py).

In memory a session is evicted after ORCH_SESSION_TTL_S. The eviction list does not survive
an orchestrator restart, so before this change a row written months ago (the "cli" row from
the test chat client, last written in January) was restored in full the next time a client
connected with the same session id, and rows from earlier runs were never removed.
"""
from __future__ import annotations

import importlib.util
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

_STORE_PATH = Path(__file__).resolve().parents[1] / "modules" / "orchestrator" / "core" / "history_store.py"
_spec = importlib.util.spec_from_file_location("orch_history_store_under_test", _STORE_PATH)
_store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_store)
HistoryStore = _store.HistoryStore

TTL_S = 3600.0
TURN = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]


class HistoryStoreRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "history.sqlite3")
        self.store = HistoryStore(self.path)
        self.addCleanup(self.store._conn.close)

    def _age(self, session_id: str, seconds: float) -> None:
        conn = sqlite3.connect(self.path)
        conn.execute(
            "UPDATE history SET updated_at = ? WHERE session_id = ?", (int(time.time() - seconds), session_id)
        )
        conn.commit()
        conn.close()

    def _session_ids(self) -> set[str]:
        conn = sqlite3.connect(self.path)
        rows = conn.execute("SELECT session_id FROM history").fetchall()
        conn.close()
        return {row[0] for row in rows}

    def test_recent_row_is_restored(self) -> None:
        self.store.save("kitchen", TURN)
        self.assertEqual(self.store.load("kitchen", TTL_S), TURN)

    def test_row_older_than_ttl_is_not_restored(self) -> None:
        self.store.save("cli", TURN)
        self._age("cli", 11 * 30 * 24 * 3600)  # eleven months, like the old test-client row
        self.assertEqual(self.store.load("cli", TTL_S), [])

    def test_load_without_max_age_keeps_the_old_behaviour(self) -> None:
        self.store.save("cli", TURN)
        self._age("cli", 10 * TTL_S)
        self.assertEqual(self.store.load("cli"), TURN)
        self.assertEqual(self.store.load("cli", 0), TURN)  # TTL 0 means "no TTL" in _evict_sessions too

    def test_purge_removes_only_expired_rows(self) -> None:
        self.store.save("old", TURN)
        self.store.save("fresh", TURN)
        self._age("old", TTL_S + 60)
        self.assertEqual(self.store.purge_older_than(TTL_S), 1)
        self.assertEqual(self._session_ids(), {"fresh"})
        self.assertEqual(self.store.purge_older_than(0), 0)


if __name__ == "__main__":
    unittest.main()
