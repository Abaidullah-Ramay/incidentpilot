"""Deterministic heuristic planner used in fixture mode (no network, no LLM).

This is *not* a replay of scripted answers: each step it reads the evidence collected so far, ranks hypotheses on
the board and picks the next untried check that could confirm the leader or test the runner-up. It discovers which
services to inspect from tool results (dependency edges, deployments, service names in log lines), not from labels.

It is clearly labelled "simulated planner" everywhere. Its evaluation numbers measure this heuristic and the
surrounding guardrails — they say nothing about LLM quality.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from incidentpilot.data.topology import SERVICES, metric_spec
from incidentpilot.domain.models import EvidenceKind, HypothesisState, RootCause
from incidentpilot.orchestration.planner import PlannerDecision, PlannerView, ToolRequest, UsageStats
from incidentpilot.orchestration.planners.drafting import draft_from_board
from incidentpilot.tools.gateway import ToolCallRecord

C = RootCause
_SERVICE_NAME = re.compile(r"\b(" + "|".join(re.escape(s) for s in SERVICES) + r")\b")
_RUNBOOK = {
    C.DB_POOL_EXHAUSTION: "rb:db-pool-exhaustion",
    C.SLOW_UPSTREAM: "rb:upstream-latency",
    C.CONFIG_REGRESSION: "rb:config-regression",
    C.QUEUE_BACKLOG: "rb:queue-backlog",
    C.FALSE_ALARM: "rb:alert-hygiene",
}


@dataclass(frozen=True)
class Check:
    tool: str
    args: tuple[tuple[str, object], ...]
    hypothesis: str
    purpose: str
    discriminating: bool = True

    def key(self) -> str:
        return self.tool + repr(sorted(self.args))

    def request(self) -> ToolRequest:
        return ToolRequest(self.tool, {**dict(self.args), "purpose": self.purpose, "hypothesis": self.hypothesis})


def _metric(svc: str, metric: str, hyp: str, why: str) -> Check | None:
    if metric_spec(svc, metric) is None:
        return None
    return Check("query_metrics", (("service", svc), ("metric", metric)), hyp, f"{why} ({svc} {metric})")


def _logs(svc: str, hyp: str, why: str, levels: tuple[str, ...] = ("ERROR", "WARN")) -> Check | None:
    if svc not in SERVICES or SERVICES[svc].external:
        return None
    return Check("query_logs", (("service", svc), ("levels", list(levels))), hyp, why)


class FixturePlanner:
    kind = "fixture"
    label = "fixture heuristic planner v1 (simulated, no LLM)"

    def __init__(self) -> None:
        self._done: set[str] = set()

    # ------------------------------------------------------------------ Planner protocol
    def observe(self, results: list[tuple[ToolRequest, ToolCallRecord]]) -> None:
        return None  # state is re-derived from the evidence each step

    def usage(self) -> UsageStats:
        return UsageStats()

    def decide(self, view: PlannerView) -> PlannerDecision:
        if view.force_report:
            return self._report(view, f"Submitting report: {view.force_reason}")
        for record in view.calls:
            self._done.add(_record_key(record))

        board = view.board
        ranked = sorted(board.states, key=lambda s: (-s.score, list(C).index(s.hypothesis)))
        leader, runner = ranked[0], ranked[1]

        triage = self._next(self._triage(view))
        if triage:
            return PlannerDecision("tools", [triage.request()], note=f"Triage: {triage.purpose}")

        if board.decisive:
            # Hypothesis testing: before concluding, run one discriminating check for the runner-up if any remains.
            tested_runner = any(r.hypothesis == runner.hypothesis.value for r in view.calls)
            if not tested_runner and runner.score > 0:
                runner_check = self._next(
                    c for c in self._checks_for(runner.hypothesis, view) if c is not None and c.discriminating
                )
                if runner_check:
                    return PlannerDecision(
                        "tools",
                        [runner_check.request()],
                        note=f"Testing competing hypothesis {runner.hypothesis.value}",
                    )
            runbook = self._next([self._runbook_check(leader.hypothesis)])
            if runbook:
                return PlannerDecision(
                    "tools",
                    [runbook.request()],
                    note=f"Reading runbook for leading hypothesis {leader.hypothesis.value}",
                )
            return self._report(
                view,
                f"{leader.hypothesis.value} is decisive (score {leader.score}, margin {leader.score - runner.score})",
            )

        for state in self._exploration_order(view, ranked):
            check = self._next(self._checks_for(state.hypothesis, view))
            if check:
                return PlannerDecision(
                    "tools",
                    [check.request()],
                    note=f"Gathering evidence for {state.hypothesis.value} (score {state.score})",
                )
        return self._report(view, "no untried checks remain; evidence is not decisive")

    # ------------------------------------------------------------------ check catalogue
    def _triage(self, view: PlannerView) -> list[Check | None]:
        b = view.brief
        checks: list[Check | None] = [
            _metric(a.service, a.metric, "triage", f"Confirm alert {a.name}") for a in b.alerts[:2]
        ]
        checks += [
            _metric(b.primary_service, "error_rate", "triage", "Establish user impact on the reported service"),
            Check(
                "get_service_dependencies",
                (("service", b.primary_service),),
                "triage",
                f"Map what {b.primary_service} depends on",
            ),
            Check("list_deployments", (), "config_regression", "List deploys and config changes in the window"),
            _logs(b.primary_service, "triage", f"Read recent errors and warnings on {b.primary_service}"),
        ]
        return checks

    def _checks_for(self, hyp: RootCause, view: PlannerView) -> list[Check | None]:
        related = self._related_services(view)
        checks: list[Check | None] = []
        if hyp is C.DB_POOL_EXHAUSTION:
            for svc in related:
                checks += [
                    _metric(svc, "db_pool_in_use", hyp.value, "Is the DB pool saturated"),
                    _metric(svc, "db_pool_wait_ms", hyp.value, "Are requests waiting for connections"),
                    _logs(svc, hyp.value, f"Look for pool timeouts in {svc}"),
                ]
            checks += [
                _metric("orders-db", "connections_active", hyp.value, "Does orders-db have connection headroom"),
                _metric("orders-db", "query_latency_p99_ms", hyp.value, "Are DB queries slow"),
            ]
        elif hyp is C.SLOW_UPSTREAM:
            for svc in related:
                checks += [
                    _metric(svc, "upstream_latency_p99_ms", hyp.value, "Did upstream latency rise"),
                    _metric(svc, "upstream_timeout_rate", hyp.value, "Are upstream calls timing out"),
                ]
                if metric_spec(svc, "upstream_latency_p99_ms"):
                    checks.append(_logs(svc, hyp.value, f"Look for upstream timeouts in {svc}"))
            if "inventory-api" in related:
                checks.append(_metric("cache-redis", "cpu_pct", hyp.value, "Is the cache saturated"))
        elif hyp is C.CONFIG_REGRESSION:
            for ev in view.evidence.values():
                if (
                    ev.kind is EvidenceKind.DEPLOYMENT
                    and ev.service
                    and 0 <= float(ev.attributes.get("minutes_before_symptom", 999)) <= 30
                ):
                    checks += [
                        _logs(ev.service, hyp.value, f"Look for config errors on {ev.service} after its deploy"),
                        _metric(
                            ev.service, "error_rate", hyp.value, f"Did {ev.service} errors start right after its deploy"
                        ),
                    ]
        elif hyp is C.QUEUE_BACKLOG:
            checks += [
                _metric("order-events", "queue_depth", hyp.value, "Is the queue backing up"),
                _metric("order-events", "publish_rate", hyp.value, "Did publish volume change"),
            ]
            for worker in ("fulfillment-worker", "notify-worker"):
                checks += [
                    _metric(worker, "replicas_ready", hyp.value, "Are consumers running"),
                    _metric(worker, "consumer_lag_s", hyp.value, "How far behind are consumers"),
                    _metric(worker, "cpu_pct", hyp.value, "Are consumers saturated"),
                    _logs(worker, hyp.value, f"Look for consumer crashes in {worker}"),
                ]
        elif hyp is C.FALSE_ALARM:
            for svc in dict.fromkeys([view.brief.primary_service, *(a.service for a in view.brief.alerts)]):
                checks += [
                    _metric(svc, "error_rate", hyp.value, "Is there real user-facing error impact"),
                    _metric(svc, "latency_p99_ms", hyp.value, "Is there real latency impact"),
                    _logs(svc, hyp.value, f"Look for benign triggers on {svc}", ("INFO", "WARN")),
                ]
        return checks

    @staticmethod
    def _runbook_check(hyp: RootCause) -> Check:
        return Check(
            "read_runbook",
            (("runbook_id", _RUNBOOK[hyp]),),
            hyp.value,
            f"Read the {hyp.value} runbook for safe remediation",
            discriminating=False,
        )

    @staticmethod
    def _related_services(view: PlannerView) -> list[str]:
        """Services discovered through tool results, strongest leads first.

        Order: the reported service, services named in its error/warning lines (most mentioned first), deploy
        targets, then plain dependency edges. Error logs naming a dependency are a sharper lead than the edge list.
        """
        mentions: dict[str, int] = {}
        deployed: list[str] = []
        callees: list[str] = []
        for ev in view.evidence.values():
            if ev.kind is EvidenceKind.LOG and ev.attributes.get("level") in ("ERROR", "WARN"):
                for name in _SERVICE_NAME.findall(str(ev.attributes.get("message", ""))):
                    mentions[name] = mentions.get(name, 0) + 1
            elif ev.kind is EvidenceKind.DEPLOYMENT and ev.service:
                deployed.append(ev.service)
            elif ev.kind is EvidenceKind.DEPENDENCY and ev.attributes.get("source") == view.brief.primary_service:
                callees.append(str(ev.attributes["target"]))
        by_mentions = sorted(mentions, key=lambda n: -mentions[n])
        found = [view.brief.primary_service, *by_mentions, *deployed, *callees]
        return [s for s in dict.fromkeys(found) if s in SERVICES and not SERVICES[s].external]

    def _exploration_order(self, view: PlannerView, ranked: list[HypothesisState]) -> list[HypothesisState]:
        """Leader first; on an all-zero board, let the symptom decide which hypothesis to open with."""
        if ranked[0].score > 0:
            return [s for s in ranked if s.score >= 0] + [s for s in ranked if s.score < 0]
        alert_metrics = {a.metric for a in view.brief.alerts}
        hint: RootCause | None = None
        if alert_metrics & {"queue_depth", "consumer_lag_s"}:
            hint = C.QUEUE_BACKLOG
        elif alert_metrics & {"synthetic_check_success", "cpu_pct"}:
            hint = C.FALSE_ALARM
        return sorted(ranked, key=lambda s: (s.hypothesis is not hint, -s.score))

    # ------------------------------------------------------------------ helpers
    def _next(self, checks: Iterable[Check | None]) -> Check | None:
        for check in checks:
            if check is not None and check.key() not in self._done:
                self._done.add(check.key())
                return check
        return None

    def _report(self, view: PlannerView, note: str) -> PlannerDecision:
        draft = draft_from_board(view.brief, view.evidence, view.signals, view.board, planner_label=self.label)
        return PlannerDecision("report", draft=draft, note=note)


def _record_key(record: ToolCallRecord) -> str:
    args = {k: v for k, v in record.raw_args.items() if k not in ("purpose", "hypothesis")}
    return record.tool + repr(sorted(args.items()))
