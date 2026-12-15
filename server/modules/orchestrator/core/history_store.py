from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from typing import Any


class HistoryStore:
    def __init__(self, path: str, logger=None) -> None:
        self._path = path
        self._log = logger
        dir_path = os.path.dirname(path)
        if dir_path:
            os.makedirs(dir_path, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS history (session_id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at INTEGER NOT NULL)"
        )
        self._conn.commit()
        self._lock = threading.Lock()

    def load(self, session_id: str, max_age_s: float | None = None) -> list[dict[str, Any]]:
        """Return the stored messages, or [] when there are none or the row is older than max_age_s."""
        if not session_id:
            return []
        with self._lock:
            cur = self._conn.execute(
                "SELECT payload, updated_at FROM history WHERE session_id = ?",
                (session_id,),
            )
            row = cur.fetchone()
        if not row:
            return []
        if max_age_s is not None and max_age_s > 0 and time.time() - float(row[1]) > max_age_s:
            # In memory this session would have been evicted (ORCH_SESSION_TTL_S). A row that
            # outlived a restart must not bring an old conversation back.
            return []
        try:
            payload = json.loads(row[0])
        except json.JSONDecodeError:
            return []
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []

    def save(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        if not session_id:
            return
        payload = json.dumps(messages, ensure_ascii=True)
        now = int(time.time())

        def _do() -> None:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO history (session_id, payload, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
                    (session_id, payload, now),
                )
                self._conn.commit()

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _do)
        except RuntimeError:
            # No running event loop (e.g., called from tests or shutdown).
            _do()

    def purge_older_than(self, max_age_s: float) -> int:
        """Delete rows not updated for max_age_s seconds. Blocking: call at start or in an executor."""
        if max_age_s <= 0:
            return 0
        cutoff = int(time.time() - max_age_s)
        with self._lock:
            cur = self._conn.execute("DELETE FROM history WHERE updated_at < ?", (cutoff,))
            self._conn.commit()
            return int(cur.rowcount or 0)

    def delete(self, session_id: str) -> None:
        if not session_id:
            return

        def _do() -> None:
            with self._lock:
                self._conn.execute("DELETE FROM history WHERE session_id = ?", (session_id,))
                self._conn.commit()

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _do)
        except RuntimeError:
            _do()
