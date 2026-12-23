"""Deterministic signal analyzers and the hypothesis board.

The analyzers turn collected evidence into weighted signals for or against each root-cause hypothesis. They are a
small, readable rule library — the kind an SRE team would encode — and they serve two purposes:

1. The fixture planner uses the board to choose what to check next and when to stop.
2. The report validator uses it to compute confidence and to *block* claims the evidence contradicts. Confidence is
   therefore derived from observed evidence, never from a model's self-rating.

Scoring: within one rule only the strongest positive and the strongest negative signal count. This stops a hundred
identical log lines (or querying five healthy pools) from swamping the board.

The rules were written against the 12 *dev* cases. Holdout cases intentionally contain patterns these rules do not
know (see data/scenarios.py), and the evaluation reports how that plays out.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from incidentpilot.domain.models import (
    HYPOTHESES,
    Evidence,
    EvidenceKind,
    HypothesisState,
    HypothesisStatus,
    RootCause,
    Signal,
)

C = RootCause

USER_FACING = frozenset({"edge-gateway", "checkout-api", "payments-api", "inventory-api", "search-api"})
DEPENDENCY_SERVERS = {"cache-redis": C.SLOW_UPSTREAM, "orders-db": C.DB_POOL_EXHAUSTION}

SUPPORTED_AT = 3
DECISIVE_SCORE = 4
DECISIVE_MARGIN = 2

_LOG_RULES: tuple[tuple[str, re.Pattern[str], RootCause, int], ...] = (
    (
        "log_pool_exhaustion",
        re.compile(r"timeout acquiring connection|connection pool exhausted|remaining connection slots", re.I),
        C.DB_POOL_EXHAUSTION,
        2,
    ),
    ("log_query_fanout", re.compile(r"issued \d+ queries", re.I), C.DB_POOL_EXHAUSTION, 1),
    (
        "log_upstream_timeout",
        re.compile(r"upstream \S+ timed out|circuit breaker opened|deadline exceeded", re.I),
        C.SLOW_UPSTREAM,
        2,
    ),
    (
        "log_config_error",
        re.compile(
            r"invalid configuration|failed to parse config|missing required setting|config validation failed", re.I
        ),
        C.CONFIG_REGRESSION,
        3,
    ),
    ("log_consumer_failure", re.compile(r"OOMKilled|rebalancing|consumer lag exceeds", re.I), C.QUEUE_BACKLOG, 2),
    (
        "log_benign_trigger",
        re.compile(r"synthetic probe .* failed|scheduled (reindex|batch|job) started", re.I),
        C.FALSE_ALARM,
        2,
    ),
)


@dataclass(frozen=True)
class AnalysisContext:
    case_id: str
    primary_service: str
    symptom_at: datetime


def _sig(rule: str, hyp: RootCause, weight: int, ev: Evidence | Iterable[Evidence], text: str) -> Signal:
    ids = (ev.evidence_id,) if isinstance(ev, Evidence) else tuple(e.evidence_id for e in ev)
    return Signal(rule=rule, hypothesis=hyp, weight=weight, evidence_ids=ids, description=text)


def _metric_signals(e: Evidence) -> list[Signal]:
    a = e.attributes
    metric, svc = a["metric"], e.service or ""
    ratio = a.get("ratio")
    util = a.get("utilisation")
    extreme = a["extreme"]
    full = a.get("missing_minutes", 0) <= 2
    out: list[Signal] = []

    if metric == "db_pool_in_use" and util is not None:
        if util >= 0.95 and (a["baseline"] / (a["capacity"] or 1)) < 0.8:
            out.append(_sig("pool_saturated", C.DB_POOL_EXHAUSTION, 3, e, f"{svc} pool reached {util:.0%} of capacity"))
        elif util < 0.85 and full:
            out.append(_sig("pool_headroom", C.DB_POOL_EXHAUSTION, -1, e, f"{svc} pool peaked at {util:.0%}"))
    elif metric == "db_pool_wait_ms" and ratio and ratio >= 20 and extreme >= 200:
        out.append(_sig("pool_wait", C.DB_POOL_EXHAUSTION, 2, e, f"{svc} pool wait up {ratio:.0f}x"))
    elif metric == "connections_active" and util is not None and util >= 0.9:
        out.append(_sig("db_connections_near_max", C.DB_POOL_EXHAUSTION, 2, e, f"orders-db connections at {util:.0%}"))
    elif metric == "query_latency_p99_ms" and ratio and ratio >= 5:
        out.append(_sig("db_query_slow", C.DB_POOL_EXHAUSTION, 1, e, f"orders-db query p99 up {ratio:.0f}x"))
    elif metric == "upstream_latency_p99_ms" and ratio is not None:
        if ratio >= 3:
            out.append(_sig("upstream_latency", C.SLOW_UPSTREAM, 3, e, f"{svc} upstream p99 up {ratio:.1f}x"))
        elif ratio < 1.5 and full:
            out.append(_sig("upstream_latency_flat", C.SLOW_UPSTREAM, -1, e, f"{svc} upstream p99 flat"))
    elif metric == "upstream_timeout_rate" and extreme >= 0.03:
        out.append(_sig("upstream_timeouts", C.SLOW_UPSTREAM, 2, e, f"{svc} upstream timeouts {extreme:.0%}"))
    elif metric == "cpu_pct" and svc in DEPENDENCY_SERVERS and extreme >= 90:
        out.append(_sig("dependency_cpu_saturated", DEPENDENCY_SERVERS[svc], 1, e, f"{svc} CPU {extreme:.0f}%"))
    elif metric == "cpu_pct" and svc in ("fulfillment-worker", "notify-worker") and extreme >= 90:
        out.append(_sig("consumer_cpu_saturated", C.QUEUE_BACKLOG, 1, e, f"{svc} CPU {extreme:.0f}%"))
    elif metric == "queue_depth" and ratio is not None:
        if ratio >= 5:
            out.append(_sig("queue_growth", C.QUEUE_BACKLOG, 3, e, f"queue depth up {ratio:.0f}x"))
        elif ratio < 1.5 and full:
            out.append(_sig("queue_flat", C.QUEUE_BACKLOG, -1, e, "queue depth flat"))
    elif metric == "oldest_message_age_s" and ratio and ratio >= 10:
        out.append(_sig("message_age", C.QUEUE_BACKLOG, 1, e, f"oldest message age up {ratio:.0f}x"))
    elif metric == "consumer_lag_s" and extreme >= 300:
        out.append(_sig("consumer_lag", C.QUEUE_BACKLOG, 2, e, f"{svc} consumer lag {extreme:.0f}s"))
    elif metric == "replicas_ready" and ratio is not None and ratio <= 0.5:
        out.append(_sig("consumers_down", C.QUEUE_BACKLOG, 2, e, f"{svc} ready replicas fell to {extreme:g}"))
    elif metric == "consume_rate" and ratio is not None and ratio <= 0.5:
        out.append(_sig("consume_rate_drop", C.QUEUE_BACKLOG, 1, e, f"{svc} consume rate fell to {ratio:.0%}"))

    if svc in USER_FACING and metric == "error_rate":
        if extreme >= 0.02 and ratio is not None and ratio >= 5:
            out.append(_sig("user_impact_errors", C.FALSE_ALARM, -3, e, f"{svc} errors reached {extreme:.0%}"))
        elif extreme < 0.01 and full:
            out.append(_sig("no_error_impact", C.FALSE_ALARM, 1, e, f"{svc} error rate stayed below 1%"))
    if svc in USER_FACING and metric == "latency_p99_ms" and ratio is not None:
        if ratio >= 3:
            out.append(_sig("user_impact_latency", C.FALSE_ALARM, -2, e, f"{svc} p99 up {ratio:.1f}x"))
        elif ratio < 1.5 and full:
            out.append(_sig("no_latency_impact", C.FALSE_ALARM, 1, e, f"{svc} p99 latency flat"))
    return out


def analyze(evidence: Iterable[Evidence], ctx: AnalysisContext) -> list[Signal]:
    """Run every rule over the evidence collected so far. Pure function of its inputs."""
    items = list(evidence)
    signals: list[Signal] = []
    for e in items:
        if e.kind is EvidenceKind.METRIC:
            signals.extend(_metric_signals(e))
        elif e.kind is EvidenceKind.LOG:
            message = str(e.attributes.get("message", ""))
            for rule, pattern, hyp, weight in _LOG_RULES:
                if pattern.search(message):
                    signals.append(_sig(rule, hyp, weight, e, f"log: {message[:90]}"))
        elif e.kind is EvidenceKind.DEPLOYMENT:
            minutes = float(e.attributes.get("minutes_before_symptom", 999))
            if 0 <= minutes <= 30:
                signals.append(
                    _sig(
                        "recent_deploy",
                        C.CONFIG_REGRESSION,
                        1,
                        e,
                        f"{e.service} deployed {minutes:g} min before the symptom alert",
                    )
                )
                if e.attributes.get("config_changes"):
                    signals.append(
                        _sig(
                            "recent_config_change",
                            C.CONFIG_REGRESSION,
                            1,
                            e,
                            f"{e.service} config changed {minutes:g} min before the symptom alert",
                        )
                    )
        elif e.kind is EvidenceKind.NO_DATA:
            if e.evidence_id.startswith(f"nodep:{ctx.case_id}:all"):
                signals.append(_sig("no_deploys", C.CONFIG_REGRESSION, -2, e, "no deployments in the window"))
            elif e.evidence_id.startswith("gap:"):
                signals.append(_sig("telemetry_gap", C.UNKNOWN, 0, e, e.summary))

    signals.extend(_onset_aligned_with_deploy(items))
    return signals


def _onset_aligned_with_deploy(items: list[Evidence]) -> list[Signal]:
    """Errors on a user-facing service starting 0–4 minutes after a deploy point at that rollout."""
    deploys = [e for e in items if e.kind is EvidenceKind.DEPLOYMENT]
    onsets = [
        e
        for e in items
        if e.kind is EvidenceKind.METRIC
        and e.attributes.get("metric") == "error_rate"
        and e.service in USER_FACING
        and e.attributes.get("first_change_ts")
    ]
    for metric in onsets:
        change = datetime.fromisoformat(str(metric.attributes["first_change_ts"]).replace("Z", "+00:00"))
        for dep in deploys:
            deployed = datetime.fromisoformat(str(dep.attributes["deployed_at"]).replace("Z", "+00:00"))
            lag = (change - deployed).total_seconds() / 60
            if 0 <= lag <= 4:
                return [
                    _sig(
                        "onset_aligned_with_deploy",
                        C.CONFIG_REGRESSION,
                        2,
                        (metric, dep),
                        f"{metric.service} errors began {lag:g} min after {dep.service} deploy",
                    )
                ]
    return []


@dataclass(frozen=True)
class BoardAssessment:
    states: list[HypothesisState]
    leader: RootCause | None
    leader_score: int
    runner_up_score: int
    decisive: bool
    gaps: list[str]

    def state(self, hypothesis: RootCause) -> HypothesisState | None:
        return next((s for s in self.states if s.hypothesis is hypothesis), None)


def assess(signals: list[Signal]) -> BoardAssessment:
    """Score hypotheses: per rule, strongest positive + strongest negative."""
    states: list[HypothesisState] = []
    for hyp in HYPOTHESES:
        hyp_signals = [s for s in signals if s.hypothesis is hyp]
        best_pos: dict[str, Signal] = {}
        best_neg: dict[str, Signal] = {}
        for s in hyp_signals:
            if s.weight > 0 and (s.rule not in best_pos or s.weight > best_pos[s.rule].weight):
                best_pos[s.rule] = s
            if s.weight < 0 and (s.rule not in best_neg or s.weight < best_neg[s.rule].weight):
                best_neg[s.rule] = s
        score = sum(s.weight for s in best_pos.values()) + sum(s.weight for s in best_neg.values())
        if not hyp_signals:
            status = HypothesisStatus.UNTESTED
        elif score >= SUPPORTED_AT:
            status = HypothesisStatus.SUPPORTED
        elif score <= -1:
            status = HypothesisStatus.REFUTED
        else:
            status = HypothesisStatus.INCONCLUSIVE
        supporting = sorted({i for s in hyp_signals if s.weight > 0 for i in s.evidence_ids})
        refuting = sorted({i for s in hyp_signals if s.weight < 0 for i in s.evidence_ids})
        states.append(
            HypothesisState(hypothesis=hyp, score=score, status=status, supporting=supporting, refuting=refuting)
        )
    ranked = sorted(states, key=lambda s: -s.score)
    leader, runner = ranked[0], ranked[1]
    decisive = leader.score >= DECISIVE_SCORE and leader.score - runner.score >= DECISIVE_MARGIN
    gaps = sorted({i for s in signals if s.rule == "telemetry_gap" for i in s.evidence_ids})
    return BoardAssessment(
        states=states,
        leader=leader.hypothesis if leader.score > 0 else None,
        leader_score=leader.score,
        runner_up_score=runner.score,
        decisive=decisive,
        gaps=gaps,
    )


def strongest_signals(signals: list[Signal], hypothesis: RootCause, limit: int = 6) -> list[Signal]:
    """The highest-weight supporting signals for one hypothesis, one per rule, for citations and summaries."""
    best: dict[str, Signal] = {}
    for s in signals:
        if s.hypothesis is hypothesis and s.weight > 0 and (s.rule not in best or s.weight > best[s.rule].weight):
            best[s.rule] = s
    return sorted(best.values(), key=lambda s: -s.weight)[:limit]
