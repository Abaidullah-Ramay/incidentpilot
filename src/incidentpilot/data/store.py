"""SQLite persistence for the synthetic dataset.

* ``write_dataset`` (seed time) rebuilds ``dataset.sqlite`` atomically from a ``GeneratedDataset``.
* ``CaseRepository`` opens the file **read-only** (``mode=ro`` URI) and is the only data path for tools and the API.
  It has no method that returns ground-truth labels or internal tags.
* ``load_labels`` is used by evaluation only.

Connections are opened per call: SQLite connections are cheap and this avoids sharing one across worker threads.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from incidentpilot.data.generator import DATASET_VERSION, GeneratedDataset, iso
from incidentpilot.data.topology import EDGES, RUNBOOKS
from incidentpilot.domain.models import (
    Alert,
    CaseBrief,
    CaseSummary,
    DependencyEdge,
    Deployment,
    GroundTruth,
    LogRecord,
    MetricPoint,
    Runbook,
)

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE cases (case_id TEXT PRIMARY KEY, split TEXT, title TEXT, severity TEXT, primary_service TEXT,
                    reported_symptom TEXT, onset TEXT, window_start TEXT, window_end TEXT);
CREATE TABLE alerts (alert_id TEXT PRIMARY KEY, case_id TEXT, name TEXT, service TEXT, metric TEXT, fired_at TEXT,
                     severity TEXT, description TEXT);
CREATE TABLE logs (log_id TEXT PRIMARY KEY, case_id TEXT, ts TEXT, service TEXT, level TEXT, message TEXT, tag TEXT);
CREATE INDEX logs_lookup ON logs (case_id, service, ts);
CREATE TABLE metric_points (case_id TEXT, service TEXT, metric TEXT, ts TEXT, value REAL);
CREATE INDEX metric_lookup ON metric_points (case_id, service, metric, ts);
CREATE TABLE deployments (deployment_id TEXT PRIMARY KEY, case_id TEXT, service TEXT, version TEXT, deployed_at TEXT,
                          summary TEXT, config_changes TEXT, tag TEXT);
CREATE TABLE runbooks (runbook_id TEXT PRIMARY KEY, title TEXT, applies_to TEXT, body TEXT);
CREATE TABLE edges (edge_id TEXT PRIMARY KEY, source TEXT, target TEXT, kind TEXT);
CREATE TABLE labels (case_id TEXT PRIMARY KEY, body TEXT);
"""


class DatasetMissingError(RuntimeError):
    """Raised when the dataset has not been seeded yet."""


def write_dataset(ds: GeneratedDataset, path: Path, seed: int) -> str:
    """Write the dataset to ``path`` atomically and return its content hash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    content_hash = ds.content_hash()
    with sqlite3.connect(tmp) as conn:
        conn.executescript(_SCHEMA)
        conn.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [
                ("version", DATASET_VERSION),
                ("seed", str(seed)),
                ("content_hash", content_hash),
            ],
        )
        conn.executemany(
            "INSERT INTO cases VALUES (:case_id,:split,:title,:severity,:primary_service,:reported_symptom,:onset,"
            ":window_start,:window_end)",
            ds.cases,
        )
        conn.executemany(
            "INSERT INTO alerts VALUES (:alert_id,:case_id,:name,:service,:metric,:fired_at,:severity,:description)",
            ds.alerts,
        )
        conn.executemany("INSERT INTO logs VALUES (:log_id,:case_id,:ts,:service,:level,:message,:tag)", ds.logs)
        conn.executemany("INSERT INTO metric_points VALUES (?,?,?,?,?)", ds.metric_points)
        conn.executemany(
            "INSERT INTO deployments VALUES (:deployment_id,:case_id,:service,:version,:deployed_at,:summary,"
            ":config_changes,:tag)",
            ds.deployments,
        )
        conn.executemany(
            "INSERT INTO runbooks VALUES (?,?,?,?)",
            [(r.runbook_id, r.title, json.dumps([c.value for c in r.applies_to]), r.body) for r in RUNBOOKS],
        )
        conn.executemany("INSERT INTO edges VALUES (?,?,?,?)", [(e.edge_id, e.source, e.target, e.kind) for e in EDGES])
        conn.executemany(
            "INSERT INTO labels VALUES (?, ?)", [(lbl.case_id, lbl.model_dump_json()) for lbl in ds.labels]
        )
    conn.close()
    tmp.replace(path)
    return content_hash


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class CaseRepository:
    """Read-only access to synthetic incidents. Every query is filtered by ``case_id``."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        if not self._path.exists():
            raise DatasetMissingError(f"dataset not found at {self._path}; run `incidentpilot seed` first")
        conn = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    # ---------------------------------------------------------------- metadata
    def meta(self) -> dict[str, str]:
        with self._conn() as c:
            return {row["key"]: row["value"] for row in c.execute("SELECT key, value FROM meta")}

    def list_cases(self) -> list[CaseSummary]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM cases ORDER BY case_id").fetchall()
        return [self._summary(r) for r in rows]

    def get_case(self, case_id: str) -> CaseSummary | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
        return self._summary(row) if row else None

    def get_brief(self, case_id: str, services: list[str]) -> CaseBrief | None:
        summary = self.get_case(case_id)
        if summary is None:
            return None
        return CaseBrief(
            **summary.model_dump(),
            alerts=self.alerts(case_id),
            services=services,
            runbook_catalog=[{"runbook_id": r.runbook_id, "title": r.title} for r in self.runbooks()],
        )

    @staticmethod
    def _summary(row: sqlite3.Row) -> CaseSummary:
        return CaseSummary(
            case_id=row["case_id"],
            title=row["title"],
            severity=row["severity"],
            primary_service=row["primary_service"],
            reported_symptom=row["reported_symptom"],
            window_start=_parse_ts(row["window_start"]),
            window_end=_parse_ts(row["window_end"]),
            split=row["split"],
        )

    # ---------------------------------------------------------------- telemetry
    def alerts(self, case_id: str) -> list[Alert]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM alerts WHERE case_id = ? ORDER BY fired_at", (case_id,)).fetchall()
        return [
            Alert(
                alert_id=r["alert_id"],
                name=r["name"],
                service=r["service"],
                metric=r["metric"],
                fired_at=_parse_ts(r["fired_at"]),
                severity=r["severity"],
                description=r["description"],
            )
            for r in rows
        ]

    def logs(
        self,
        case_id: str,
        service: str,
        start: datetime,
        end: datetime,
        levels: list[str],
        contains: str | None,
        limit: int,
    ) -> tuple[list[LogRecord], int]:
        """Return up to ``limit`` matching lines (newest last) and the total match count."""
        where = "case_id = ? AND service = ? AND ts >= ? AND ts <= ?"
        params: list[Any] = [case_id, service, iso(start), iso(end)]
        if levels:
            where += f" AND level IN ({','.join('?' * len(levels))})"
            params.extend(levels)
        if contains:
            # Parameterised LIKE with escaped wildcards: user text can never alter the query structure.
            escaped = contains.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where += " AND message LIKE ? ESCAPE '\\'"
            params.append(f"%{escaped}%")
        with self._conn() as c:
            total = c.execute(f"SELECT COUNT(*) FROM logs WHERE {where}", params).fetchone()[0]  # noqa: S608
            rows = c.execute(
                f"SELECT log_id, ts, service, level, message FROM logs WHERE {where} ORDER BY ts LIMIT ?",  # noqa: S608
                [*params, limit],
            ).fetchall()
        return [
            LogRecord(
                log_id=r["log_id"], ts=_parse_ts(r["ts"]), service=r["service"], level=r["level"], message=r["message"]
            )
            for r in rows
        ], int(total)

    def metric_points(
        self, case_id: str, service: str, metric: str, start: datetime, end: datetime
    ) -> list[MetricPoint]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT ts, value FROM metric_points WHERE case_id = ? AND service = ? AND metric = ? "
                "AND ts >= ? AND ts <= ? ORDER BY ts",
                (case_id, service, metric, iso(start), iso(end)),
            ).fetchall()
        return [MetricPoint(ts=_parse_ts(r["ts"]), value=r["value"]) for r in rows]

    def deployments(self, case_id: str, start: datetime, end: datetime, service: str | None) -> list[Deployment]:
        sql = "SELECT * FROM deployments WHERE case_id = ? AND deployed_at >= ? AND deployed_at <= ?"
        params: list[Any] = [case_id, iso(start), iso(end)]
        if service:
            sql += " AND service = ?"
            params.append(service)
        with self._conn() as c:
            rows = c.execute(sql + " ORDER BY deployed_at", params).fetchall()
        return [
            Deployment(
                deployment_id=r["deployment_id"],
                service=r["service"],
                version=r["version"],
                deployed_at=_parse_ts(r["deployed_at"]),
                summary=r["summary"],
                config_changes=json.loads(r["config_changes"]),
            )
            for r in rows
        ]

    def edges(self) -> list[DependencyEdge]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM edges ORDER BY edge_id").fetchall()
        return [
            DependencyEdge(edge_id=r["edge_id"], source=r["source"], target=r["target"], kind=r["kind"]) for r in rows
        ]

    def runbooks(self) -> list[Runbook]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM runbooks ORDER BY runbook_id").fetchall()
        return [
            Runbook(
                runbook_id=r["runbook_id"], title=r["title"], applies_to=json.loads(r["applies_to"]), body=r["body"]
            )
            for r in rows
        ]

    def runbook(self, runbook_id: str) -> Runbook | None:
        return next((r for r in self.runbooks() if r.runbook_id == runbook_id), None)


def load_labels(path: Path) -> dict[str, GroundTruth]:
    """Ground truth for evaluation. Deliberately not a ``CaseRepository`` method so tools cannot reach it."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT case_id, body FROM labels").fetchall()
    finally:
        conn.close()
    return {case_id: GroundTruth.model_validate_json(body) for case_id, body in rows}
