"""Fixed scripted baseline: the "single retrieval pass" the product brief argues is not enough.

Always the same three calls — primary metric, primary logs, deployments — then keyword rules, in a fixed order, with
no follow-up queries and no dependency walk. It runs through the same gateway, graph and validator as the agent, so the
comparison isolates the investigation strategy.
"""

from __future__ import annotations

from incidentpilot.data.topology import metric_spec
from incidentpilot.domain.models import EvidenceKind, RootCause
from incidentpilot.orchestration.planner import PlannerDecision, PlannerView, ToolRequest, UsageStats
from incidentpilot.orchestration.planners.drafting import draft_from_board
from incidentpilot.tools.gateway import ToolCallRecord

C = RootCause


class BaselineInvestigator:
    kind = "baseline"
    label = "fixed scripted baseline v1 (no LLM)"

    def __init__(self) -> None:
        self._step = 0

    def observe(self, results: list[tuple[ToolRequest, ToolCallRecord]]) -> None:
        return None

    def usage(self) -> UsageStats:
        return UsageStats()

    def _script(self, view: PlannerView) -> list[ToolRequest]:
        primary = view.brief.primary_service
        metric = next((m for m in ("error_rate", "queue_depth", "cpu_pct") if metric_spec(primary, m)), "error_rate")
        return [
            ToolRequest(
                "query_metrics",
                {
                    "service": primary,
                    "metric": metric,
                    "purpose": "Fixed step 1: primary metric",
                    "hypothesis": "triage",
                },
            ),
            ToolRequest(
                "query_logs",
                {"service": primary, "purpose": "Fixed step 2: primary error/warn logs", "hypothesis": "triage"},
            ),
            ToolRequest(
                "list_deployments",
                {"purpose": "Fixed step 3: deployments in window", "hypothesis": "config_regression"},
            ),
        ]

    def decide(self, view: PlannerView) -> PlannerDecision:
        script = self._script(view)
        if self._step < len(script) and not view.force_report:
            request = script[self._step]
            self._step += 1
            return PlannerDecision("tools", [request], note=request.args["purpose"])
        cause = self._classify(view)
        draft = draft_from_board(
            view.brief, view.evidence, view.signals, view.board, planner_label=self.label, forced_cause=cause
        )
        return PlannerDecision("report", draft=draft, note=f"Keyword rules chose {cause.value}")

    @staticmethod
    def _classify(view: PlannerView) -> RootCause:
        logs = " ".join(
            str(e.attributes.get("message", "")).lower()
            for e in view.evidence.values()
            if e.kind is EvidenceKind.LOG and e.attributes.get("level") in ("ERROR", "WARN")
        )
        recent_deploy = any(
            e.kind is EvidenceKind.DEPLOYMENT and 0 <= float(e.attributes.get("minutes_before_symptom", 999)) <= 30
            for e in view.evidence.values()
        )
        metric = next((e for e in view.evidence.values() if e.kind is EvidenceKind.METRIC), None)
        ratio = metric.attributes.get("ratio") if metric else None
        if "pool" in logs or "connection" in logs:
            return C.DB_POOL_EXHAUSTION
        if "timed out" in logs or "timeout" in logs or "circuit" in logs:
            return C.SLOW_UPSTREAM
        if recent_deploy:
            return C.CONFIG_REGRESSION
        if metric and metric.attributes.get("metric") == "queue_depth" and ratio and ratio > 2:
            return C.QUEUE_BACKLOG
        if ratio is not None and ratio < 1.5:
            return C.FALSE_ALARM
        return C.UNKNOWN
