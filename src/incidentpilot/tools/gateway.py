"""Case-scoped tool gateway: the only way a planner can touch incident data.

Responsibilities (all enforced here, in code, regardless of what a planner asks for):

* **Allowlist.** Exactly five read-only tools are registered. Any other name (``run_shell``, ``restart_service``…)
  is rejected with ``tool_not_allowed``. There is no mutation path in the codebase at all.
* **Case scope.** A gateway is constructed for one case. Every query is filtered by that case ID; services must exist
  in the platform map; time windows must sit inside the case window. Extra arguments are forbidden.
* **Bounded output.** Result sizes are capped (log lines, metric points) so tool output cannot flood the context.
* **Normalisation.** Results become ``Evidence`` entries with stable, citable IDs.
* **Duplicate detection.** Identical (tool, args) calls are not re-executed; the caller is told which evidence it
  already holds. Repeats are counted by the graph and bounded.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import ValidationError

from incidentpilot.data.generator import iso
from incidentpilot.data.store import CaseRepository
from incidentpilot.data.topology import SERVICES, metric_spec
from incidentpilot.domain.models import CaseBrief, Evidence, EvidenceKind
from incidentpilot.tools.schemas import (
    TOOL_ARG_MODELS,
    GetServiceDependenciesArgs,
    ListDeploymentsArgs,
    QueryLogsArgs,
    QueryMetricsArgs,
    ReadRunbookArgs,
    TimeWindow,
    ToolArgs,
)

CallStatus = Literal["ok", "rejected", "error", "duplicate"]

MAX_LOG_LINES_RETURNED = 20
MAX_METRIC_POINTS_RETURNED = 36
MAX_RAW_ARGS_BYTES = 4_000


class ToolRejected(Exception):
    """Raised for requests the gateway refuses (validation, scope). Message is safe to return to the planner."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class ToolCallRecord:
    """One executed (or refused) tool call. Persisted as an event and shown in the UI."""

    index: int
    tool: str
    raw_args: dict[str, Any]
    purpose: str
    hypothesis: str
    status: CallStatus
    result: dict[str, Any]
    evidence_ids: list[str] = field(default_factory=list)
    new_evidence_ids: list[str] = field(default_factory=list)
    error_code: str | None = None
    duration_ms: float = 0.0

    def to_event(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "tool": self.tool,
            "args": {k: v for k, v in self.raw_args.items() if k not in ("purpose", "hypothesis")},
            "purpose": self.purpose,
            "hypothesis": self.hypothesis,
            "status": self.status,
            "error_code": self.error_code,
            "evidence_ids": self.evidence_ids,
            "new_evidence_ids": self.new_evidence_ids,
            "result": self.result,
            "duration_ms": round(self.duration_ms, 1),
        }


_NORMALISE = re.compile(r"\b[0-9a-f]{8}\b|\d+")


def _pattern(message: str) -> str:
    """Collapse numbers/request IDs so similar lines group together (``timeout after #ms``)."""
    return _NORMALISE.sub("#", message)


class ToolGateway:
    """Executes allowlisted, validated, case-scoped read-only queries and records evidence."""

    TOOL_NAMES: frozenset[str] = frozenset(TOOL_ARG_MODELS)

    def __init__(self, repo: CaseRepository, brief: CaseBrief) -> None:
        self._repo = repo
        self.brief = brief
        self.case_id = brief.case_id
        self.evidence: dict[str, Evidence] = {}
        self.calls: list[ToolCallRecord] = []
        self._seen: dict[str, ToolCallRecord] = {}
        # Deploy timing is measured against the reported service's own alert, not the earliest alert overall:
        # unrelated alerts often fire first and would make the actual trigger look like it came "after" the incident.
        primary_alerts = [a.fired_at for a in brief.alerts if a.service == brief.primary_service]
        self._symptom_at = min(primary_alerts or [a.fired_at for a in brief.alerts] or [brief.window_start])

    @property
    def symptom_at(self) -> datetime:
        """Reference time for "how long before the incident": earliest alert on the reported service."""
        return self._symptom_at

    # ------------------------------------------------------------------ public entry point
    def execute(self, tool: str, raw_args: dict[str, Any]) -> ToolCallRecord:
        index = len(self.calls) + 1
        started = time.perf_counter()
        purpose = str(raw_args.get("purpose", ""))[:240]
        hypothesis = str(raw_args.get("hypothesis", "triage"))[:40]
        try:
            if tool not in self.TOOL_NAMES:
                raise ToolRejected(
                    "tool_not_allowed", f"tool '{tool[:60]}' is not available; allowed tools: {sorted(self.TOOL_NAMES)}"
                )
            if len(json.dumps(raw_args, default=str)) > MAX_RAW_ARGS_BYTES:
                raise ToolRejected("args_too_large", "tool arguments exceed the size limit")
            args = self._validate(tool, raw_args)
            key = self._dedupe_key(tool, args)
            if key in self._seen:
                original = self._seen[key]
                record = ToolCallRecord(
                    index,
                    tool,
                    raw_args,
                    purpose,
                    hypothesis,
                    "duplicate",
                    {
                        "note": f"identical to call #{original.index}; evidence already collected",
                        "evidence_ids": original.evidence_ids[:20],
                    },
                    evidence_ids=original.evidence_ids,
                    error_code="duplicate_call",
                )
            else:
                result, evidence = self._dispatch(tool, args)
                new_ids = [e.evidence_id for e in evidence if e.evidence_id not in self.evidence]
                for item in evidence:
                    self.evidence.setdefault(item.evidence_id, item.model_copy(update={"collected_by_call": index}))
                record = ToolCallRecord(
                    index,
                    tool,
                    raw_args,
                    purpose,
                    hypothesis,
                    "ok",
                    result,
                    evidence_ids=[e.evidence_id for e in evidence],
                    new_evidence_ids=new_ids,
                )
                self._seen[key] = record
        except ToolRejected as exc:
            record = ToolCallRecord(
                index, tool, raw_args, purpose, hypothesis, "rejected", {"error": exc.message}, error_code=exc.code
            )
        record.duration_ms = (time.perf_counter() - started) * 1000
        self.calls.append(record)
        return record

    def refuse(self, tool: str, raw_args: dict[str, Any], code: str, message: str) -> ToolCallRecord:
        """Record a request the graph blocked before execution (e.g. budget exhausted). Nothing is queried."""
        record = ToolCallRecord(
            len(self.calls) + 1,
            tool,
            raw_args,
            str(raw_args.get("purpose", ""))[:240],
            str(raw_args.get("hypothesis", "triage"))[:40],
            "rejected",
            {"error": message},
            error_code=code,
        )
        self.calls.append(record)
        return record

    # ------------------------------------------------------------------ validation and scope
    def _validate(self, tool: str, raw_args: dict[str, Any]) -> ToolArgs:
        model = TOOL_ARG_MODELS[tool]
        try:
            args = model.model_validate(raw_args)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'args'}: {e['msg']}" for e in exc.errors()[:5]
            )
            raise ToolRejected("invalid_arguments", f"invalid arguments for {tool}: {problems}") from None
        service = getattr(args, "service", None)
        if service is not None and service not in self.brief.services:
            raise ToolRejected(
                "out_of_scope_service", f"service '{service}' is not part of this incident's service map"
            )
        if isinstance(args, TimeWindow):
            start = args.start or self.brief.window_start
            end = args.end or self.brief.window_end
            if start.tzinfo is None or end.tzinfo is None:
                raise ToolRejected("invalid_arguments", "start/end must include a timezone (use UTC, e.g. ...Z)")
            if start < self.brief.window_start or end > self.brief.window_end:
                raise ToolRejected(
                    "out_of_scope_window",
                    f"time range must stay inside the case window {iso(self.brief.window_start)} – "
                    f"{iso(self.brief.window_end)}",
                )
            if start >= end:
                raise ToolRejected("invalid_arguments", "start must be before end")
            args = args.model_copy(update={"start": start, "end": end})
        return args

    @staticmethod
    def _dedupe_key(tool: str, args: ToolArgs) -> str:
        payload = args.model_dump(mode="json", exclude={"purpose", "hypothesis"})
        return tool + json.dumps(payload, sort_keys=True)

    def _dispatch(self, tool: str, args: ToolArgs) -> tuple[dict[str, Any], list[Evidence]]:
        if isinstance(args, QueryLogsArgs):
            return self._query_logs(args)
        if isinstance(args, QueryMetricsArgs):
            return self._query_metrics(args)
        if isinstance(args, ListDeploymentsArgs):
            return self._list_deployments(args)
        if isinstance(args, GetServiceDependenciesArgs):
            return self._dependencies(args)
        if isinstance(args, ReadRunbookArgs):
            return self._runbook(args)
        raise ToolRejected("tool_not_allowed", f"no handler for {tool}")  # unreachable: registry and handlers match

    # ------------------------------------------------------------------ handlers
    def _query_logs(self, a: QueryLogsArgs) -> tuple[dict[str, Any], list[Evidence]]:
        assert a.start is not None and a.end is not None
        if SERVICES[a.service].external:
            raise ToolRejected("no_telemetry", f"{a.service} is an external dependency with no first-party logs")
        lines, total = self._repo.logs(self.case_id, a.service, a.start, a.end, list(a.levels), a.contains, a.limit)
        groups: dict[str, list[Any]] = {}
        for line in lines:
            groups.setdefault(_pattern(line.message), []).append(line)
        patterns = sorted(groups.items(), key=lambda kv: -len(kv[1]))
        evidence = [
            Evidence(
                evidence_id=line.log_id,
                kind=EvidenceKind.LOG,
                service=line.service,
                summary=f"[{line.level}] {iso(line.ts)} {line.message}"[:300],
                collected_by_call=0,
                attributes={"level": line.level, "ts": iso(line.ts), "message": line.message},
            )
            for line in lines
        ]
        result = {
            "service": a.service,
            "window": [iso(a.start), iso(a.end)],
            "levels": list(a.levels),
            "total_matches": total,
            "returned": len(lines),
            "truncated": total > len(lines),
            "level_counts": dict(Counter(line.level for line in lines)),
            "patterns": [
                {
                    "pattern": pat[:200],
                    "count": len(items),
                    "first": iso(items[0].ts),
                    "last": iso(items[-1].ts),
                    "example_ids": [i.log_id for i in items[:3]],
                }
                for pat, items in patterns[:8]
            ],
            "lines": [
                {"id": line.log_id, "ts": iso(line.ts), "level": line.level, "message": line.message[:240]}
                for line in lines[:MAX_LOG_LINES_RETURNED]
            ],
        }
        if not lines:
            result["note"] = "no matching log lines"
        return result, evidence

    def _query_metrics(self, a: QueryMetricsArgs) -> tuple[dict[str, Any], list[Evidence]]:
        assert a.start is not None and a.end is not None
        svc = SERVICES[a.service]
        if svc.external:
            raise ToolRejected(
                "no_telemetry", f"{a.service} is external; no first-party metrics. Observe it through its callers."
            )
        spec = metric_spec(a.service, a.metric)
        if spec is None:
            raise ToolRejected(
                "unknown_metric",
                f"metric '{a.metric}' not found for {a.service}; available: {[m.name for m in svc.metrics]}",
            )
        points = self._repo.metric_points(self.case_id, a.service, a.metric, a.start, a.end)
        series_id = f"met:{self.case_id}:{a.service}:{a.metric}"
        expected = int((a.end - a.start).total_seconds() // 60) + 1
        evidence: list[Evidence] = []
        missing = max(0, expected - len(points))
        gap_note = None
        if missing > max(2, expected // 10):
            gap_start, gap_end = _largest_gap(points, a.start, a.end)
            gap_note = f"{missing} of {expected} minutes missing (largest gap {iso(gap_start)} – {iso(gap_end)})"
            evidence.append(
                Evidence(
                    evidence_id=f"gap:{self.case_id}:{a.service}:{a.metric}",
                    kind=EvidenceKind.NO_DATA,
                    service=a.service,
                    summary=f"{a.service} {a.metric}: telemetry gap — {gap_note}",
                    collected_by_call=0,
                    attributes={
                        "metric": a.metric,
                        "missing_minutes": missing,
                        "expected_minutes": expected,
                        "gap_start": iso(gap_start),
                        "gap_end": iso(gap_end),
                    },
                )
            )
        if not points:
            return {
                "series_id": None,
                "service": a.service,
                "metric": a.metric,
                "note": "no data in window",
                "telemetry_gap": gap_note,
            }, evidence

        stats = summarise_series([p.value for p in points], [p.ts for p in points], spec.lower_is_worse)
        util = (stats["extreme"] / spec.capacity) if spec.capacity else None
        summary = (
            f"{a.service} {a.metric} ({spec.unit}): baseline {stats['baseline']:.4g}, "
            f"{'min' if spec.lower_is_worse else 'max'} {stats['extreme']:.4g} at {stats['extreme_ts']}"
            + (
                f" = {util:.0%} of capacity {spec.capacity:g}"
                if util is not None and spec.capacity not in (None, 1.0)
                else ""
            )
            + (f"; ratio {stats['ratio']:.2f}x" if stats["ratio"] is not None else "")
            + (
                f"; first sustained change {stats['first_change_ts']}"
                if stats["first_change_ts"]
                else "; no sustained change"
            )
        )
        attrs: dict[str, Any] = {
            "metric": a.metric,
            "unit": spec.unit,
            "capacity": spec.capacity,
            "lower_is_worse": spec.lower_is_worse,
            "utilisation": round(util, 4) if util is not None else None,
            **stats,
            "missing_minutes": missing,
        }
        evidence.insert(
            0,
            Evidence(
                evidence_id=series_id,
                kind=EvidenceKind.METRIC,
                service=a.service,
                summary=summary,
                collected_by_call=0,
                attributes=attrs,
            ),
        )
        step = max(
            1, len(points) // MAX_METRIC_POINTS_RETURNED + (1 if len(points) % MAX_METRIC_POINTS_RETURNED else 0)
        )
        result = {
            "series_id": series_id,
            "summary": summary,
            "stats": {k: v for k, v in attrs.items() if k not in ("metric",)},
            "telemetry_gap": gap_note,
            "points": [[iso(p.ts), p.value] for p in points[::step]],
        }
        return result, evidence

    def _list_deployments(self, a: ListDeploymentsArgs) -> tuple[dict[str, Any], list[Evidence]]:
        assert a.start is not None and a.end is not None
        deploys = self._repo.deployments(self.case_id, a.start, a.end, a.service)
        evidence = []
        for d in deploys:
            minutes = round((self._symptom_at - d.deployed_at).total_seconds() / 60, 1)
            rel = f"{minutes:g} min before symptom alert" if minutes >= 0 else f"{-minutes:g} min after symptom alert"
            cfg = f"; config: {d.config_changes}" if d.config_changes else "; code-only change"
            evidence.append(
                Evidence(
                    evidence_id=d.deployment_id,
                    kind=EvidenceKind.DEPLOYMENT,
                    service=d.service,
                    summary=f"{d.service} {d.version} at {iso(d.deployed_at)} ({rel}): {d.summary}{cfg}"[:400],
                    collected_by_call=0,
                    attributes={
                        "version": d.version,
                        "deployed_at": iso(d.deployed_at),
                        "config_changes": d.config_changes,
                        "minutes_before_symptom": minutes,
                    },
                )
            )
        if not deploys:
            scope = a.service or "all"
            evidence.append(
                Evidence(
                    evidence_id=f"nodep:{self.case_id}:{scope}",
                    kind=EvidenceKind.NO_DATA,
                    service=a.service,
                    summary=f"no deployments for {scope} between {iso(a.start)} and {iso(a.end)}",
                    collected_by_call=0,
                    attributes={"scope": scope},
                )
            )
        return {
            "window": [iso(a.start), iso(a.end)],
            "symptom_alert_at": iso(self._symptom_at),
            "deployments": [{"id": e.evidence_id, "summary": e.summary} for e in evidence],
        }, evidence

    def _dependencies(self, a: GetServiceDependenciesArgs) -> tuple[dict[str, Any], list[Evidence]]:
        edges = [e for e in self._repo.edges() if a.service in (e.source, e.target)]
        evidence = [
            Evidence(
                evidence_id=e.edge_id,
                kind=EvidenceKind.DEPENDENCY,
                service=a.service,
                summary=f"{e.source} → {e.target} ({e.kind})",
                collected_by_call=0,
                attributes={"source": e.source, "target": e.target, "kind": e.kind},
            )
            for e in edges
        ]
        return {
            "service": a.service,
            "owner_team": SERVICES[a.service].owner_team,
            "description": SERVICES[a.service].description,
            "calls": [{"id": e.edge_id, "service": e.target, "kind": e.kind} for e in edges if e.source == a.service],
            "called_by": [
                {"id": e.edge_id, "service": e.source, "kind": e.kind} for e in edges if e.target == a.service
            ],
            "metrics_available": [m.name for m in SERVICES[a.service].metrics],
        }, evidence

    def _runbook(self, a: ReadRunbookArgs) -> tuple[dict[str, Any], list[Evidence]]:
        rb = self._repo.runbook(a.runbook_id)
        if rb is None:
            raise ToolRejected(
                "unknown_runbook",
                f"runbook '{a.runbook_id}' not in catalog: {[r['runbook_id'] for r in self.brief.runbook_catalog]}",
            )
        evidence = [
            Evidence(
                evidence_id=rb.runbook_id,
                kind=EvidenceKind.RUNBOOK,
                service=None,
                summary=f"Runbook: {rb.title}",
                collected_by_call=0,
                attributes={"applies_to": [c.value for c in rb.applies_to]},
            )
        ]
        return {"runbook_id": rb.runbook_id, "title": rb.title, "body": rb.body}, evidence


def summarise_series(values: list[float], stamps: list[datetime], lower_is_worse: bool) -> dict[str, Any]:
    """Direction-aware summary used by both the tool output and the signal analyzers.

    Baseline is the median of the first third of the range (the case window starts an hour before onset, so this
    is pre-incident data when the full window is queried). "First sustained change" is the first of two consecutive
    points deviating by more than 50% from baseline.
    """
    head = values[: max(3, len(values) // 3)]
    baseline = statistics.median(head)
    extreme_idx = (
        min(range(len(values)), key=values.__getitem__)
        if lower_is_worse
        else max(range(len(values)), key=values.__getitem__)
    )
    extreme = values[extreme_idx]
    ratio = (extreme / baseline) if baseline > 0 else None
    first_change = None
    tolerance = max(abs(baseline) * 0.5, 1e-3)
    for i in range(len(head), len(values) - 1):
        if abs(values[i] - baseline) > tolerance and abs(values[i + 1] - baseline) > tolerance:
            first_change = iso(stamps[i])
            break
    return {
        "baseline": round(baseline, 4),
        "extreme": round(extreme, 4),
        "extreme_ts": iso(stamps[extreme_idx]),
        "ratio": round(ratio, 3) if ratio is not None else None,
        "last": round(values[-1], 4),
        "first_change_ts": first_change,
        "points": len(values),
    }


def _largest_gap(points: list[Any], start: datetime, end: datetime) -> tuple[datetime, datetime]:
    stamps = [start - timedelta(minutes=1), *(p.ts for p in points), end + timedelta(minutes=1)]
    best = max(range(len(stamps) - 1), key=lambda i: stamps[i + 1] - stamps[i])
    return stamps[best] + timedelta(minutes=1), stamps[best + 1] - timedelta(minutes=1)
