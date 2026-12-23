"""Persistence for investigation runs and their event streams (``runs.sqlite``).

Concurrency: one worker thread writes a given run's events; the API reads concurrently. SQLite in WAL mode with a busy
timeout handles that safely. Connections are per call so no connection is shared across threads.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from incidentpilot.observability.events import now_iso, redact

_SCHEMA = """
CREATE TABLE IF NOT EXISTS investigations (
    run_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, planner_kind TEXT NOT NULL, planner_label TEXT, mode TEXT,
    status TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, limits TEXT, report TEXT,
    usage TEXT, stats TEXT, error TEXT, idempotency_key TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
"""

_JSON_COLUMNS = ("limits", "report", "usage", "stats")


class RunStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(_SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def create(
        self,
        run_id: str,
        case_id: str,
        planner_kind: str,
        planner_label: str,
        mode: str,
        limits: dict[str, Any],
        idempotency_key: str | None,
    ) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO investigations (run_id, case_id, planner_kind, planner_label, mode, status, created_at, "
                "limits, idempotency_key) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    case_id,
                    planner_kind,
                    planner_label,
                    mode,
                    "queued",
                    now_iso(),
                    json.dumps(limits),
                    idempotency_key,
                ),
            )

    def by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM investigations WHERE idempotency_key = ?", (key,)).fetchone()
        return self._row(row) if row else None

    def update(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols, values = [], []
        for key, value in fields.items():
            cols.append(f"{key} = ?")
            values.append(json.dumps(redact(value)) if key in _JSON_COLUMNS else value)
        with self._conn() as c:
            c.execute(f"UPDATE investigations SET {', '.join(cols)} WHERE run_id = ?", [*values, run_id])  # noqa: S608

    def get(self, run_id: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM investigations WHERE run_id = ?", (run_id,)).fetchone()
        return self._row(row) if row else None

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM investigations ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def append_event(self, run_id: str, seq: int, event_type: str, payload: dict[str, Any]) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO events VALUES (?,?,?,?,?)",
                (run_id, seq, now_iso(), event_type, json.dumps(redact(payload), default=str)),
            )

    def events(self, run_id: str, after: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT seq, ts, type, payload FROM events WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                (run_id, after, limit),
            ).fetchall()
        return [{"seq": r["seq"], "ts": r["ts"], "type": r["type"], "payload": json.loads(r["payload"])} for r in rows]

    def mark_interrupted(self) -> int:
        """Runs left 'queued'/'running' by a previous process can never finish; mark them failed on startup."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE investigations SET status = 'failed', error = 'interrupted by server restart', "
                "finished_at = ? WHERE status IN ('queued', 'running')",
                (now_iso(),),
            )
            return cur.rowcount

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for key in _JSON_COLUMNS:
            if data.get(key):
                data[key] = json.loads(data[key])
        data.pop("idempotency_key", None)
        return data
