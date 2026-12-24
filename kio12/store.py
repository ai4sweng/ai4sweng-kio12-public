"""Durable idempotency store (workflow-contract.md:53).

Same record and semantics as AI4SWENG-KIO3 src/features/kio1_task/models.py:11-33 and
src/services/repositories/kio1_task_repository.py (reserve / complete / get), but in one SQLite file on a
volume instead of a Postgres container: one process, one writer, no migrations.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kio1_task_execution (
    idempotency_key  TEXT PRIMARY KEY,
    workflow_id      TEXT NOT NULL,
    step_id          TEXT NOT NULL,
    agent_id         TEXT NOT NULL,
    request_hash     TEXT NOT NULL,
    status           TEXT NOT NULL,
    response_payload TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
)
"""


@dataclass
class Execution:
    idempotency_key: str
    workflow_id: str
    step_id: str
    agent_id: str
    request_hash: str
    status: str
    response_payload: Optional[dict[str, Any]]


class TaskStore:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(_SCHEMA)

    def reserve(self, e: Execution) -> tuple[bool, Execution]:
        """Atomically insert an in_progress record; return (True, e) or (False, existing)."""
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO kio1_task_execution "
                "(idempotency_key, workflow_id, step_id, agent_id, request_hash, status) VALUES (?,?,?,?,?,?)",
                (e.idempotency_key, e.workflow_id, e.step_id, e.agent_id, e.request_hash, "in_progress"))
            if cur.rowcount == 1:
                return True, e
            existing = self._get(e.idempotency_key)
            assert existing is not None
            return False, existing

    def complete(self, key: str, status: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE kio1_task_execution SET status=?, response_payload=?, "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE idempotency_key=?",
                (status, json.dumps(payload, allow_nan=False), key))

    def get(self, key: str) -> Optional[Execution]:
        with self._lock:
            return self._get(key)

    def _get(self, key: str) -> Optional[Execution]:
        row = self._db.execute(
            "SELECT idempotency_key, workflow_id, step_id, agent_id, request_hash, status, response_payload "
            "FROM kio1_task_execution WHERE idempotency_key=?", (key,)).fetchone()
        if row is None:
            return None
        return Execution(*row[:6], json.loads(row[6]) if row[6] else None)

    def stale_in_progress(self) -> list[str]:
        """Keys left in_progress by a crash/restart (need operator reconciliation, workflow-contract.md:53)."""
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT idempotency_key FROM kio1_task_execution WHERE status='in_progress'")]
