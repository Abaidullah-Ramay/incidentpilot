"""Deterministic report drafting from the evidence board (used by the fixture and baseline planners).

The live planner writes its own draft; this module exists so the non-LLM planners produce the same report shape
from collected evidence, with remediation templates taken from the runbooks' "safe actions".
"""

from __future__ import annotations

from incidentpilot.data.topology import SERVICES
from incidentpilot.domain.models import (
    CaseBrief,
    Evidence,
    EvidenceKind,
    HypothesisAssessment,
    RemediationProposal,
    RemediationType,
    ReportDraft,
    RootCause,
    Signal,
)
from incidentpilot.domain.signals import BoardAssessment, strongest_signals

R = RemediationType
C = RootCause

_UPSTREAM_TARGET = {"payments-api": "fraud-partner", "inventory-api": "cache-redis"}

_REMEDIATION: dict[RootCause, list[tuple[RemediationType, str, str]]] = {
    C.DB_POOL_EXHAUSTION: [
        (
            R.ADJUST_CONNECTION_POOL,
            "Temporarily raise the pool size on {svc} only if orders-db has connection headroom; "
            "fix the query or connection pattern that holds connections.",
            "Raising pools can overload orders-db.",
        ),
        (R.ESCALATE_TO_OWNER, "Hand off to {team} with the pool and log evidence.", ""),
    ],
    C.SLOW_UPSTREAM: [
        (
            R.ENABLE_CIRCUIT_BREAKER,
            "Enable or tighten the circuit breaker / fallback path for calls to {svc}.",
            "Fallback behaviour must be acceptable to the business (e.g. skip fraud scoring).",
        ),
        (R.ESCALATE_TO_OWNER, "Escalate to the owner of {svc} (vendor or internal team) with latency evidence.", ""),
    ],
    C.CONFIG_REGRESSION: [
        (
            R.REVERT_CONFIG,
            "Revert the configuration change on {svc} from the most recent deployment.",
            "Confirm no dependent change shipped with it.",
        ),
    ],
    C.QUEUE_BACKLOG: [
        (
            R.SCALE_CONSUMERS,
            "Restore consumer capacity for {svc} (scale replicas or fix the crash cause); do not purge the queue.",
            "Scaling without fixing OOM limits will crash-loop again.",
        ),
        (R.ESCALATE_TO_OWNER, "Notify {team} about the backlog and expected drain time.", ""),
    ],
    C.FALSE_ALARM: [
        (
            R.TUNE_ALERT,
            "Tune or temporarily silence the paging rule with an expiry, and ticket the trigger's owner.",
            "Silencing hides real incidents if impact metrics are wrong.",
        ),
    ],
}


def root_service_for(cause: RootCause, signals: list[Signal], evidence: dict[str, Evidence]) -> str | None:
    """Pick the service the strongest signal points at (with upstream calls mapped to their target)."""
    for sig in strongest_signals(signals, cause):
        for eid in sig.evidence_ids:
            ev = evidence.get(eid)
            if ev is None or ev.service is None:
                continue
            if cause is C.SLOW_UPSTREAM and ev.kind is EvidenceKind.METRIC and ev.service in _UPSTREAM_TARGET:
                return _UPSTREAM_TARGET[ev.service]
            if cause is C.CONFIG_REGRESSION and ev.kind is not EvidenceKind.DEPLOYMENT:
                continue
            if cause is C.FALSE_ALARM:
                return None
            return ev.service
    return None


def draft_from_board(
    brief: CaseBrief,
    evidence: dict[str, Evidence],
    signals: list[Signal],
    board: BoardAssessment,
    *,
    planner_label: str,
    decide_unknown_when_not_decisive: bool = True,
    forced_cause: RootCause | None = None,
) -> ReportDraft:
    cause = forced_cause or (board.leader if board.decisive or not decide_unknown_when_not_decisive else None)
    cause = cause or C.UNKNOWN
    cited: list[str] = []
    if cause is not C.UNKNOWN:
        for sig in strongest_signals(signals, cause):
            cited.extend(i for i in sig.evidence_ids[:2] if i not in cited)
        runbooks = [
            e.evidence_id
            for e in evidence.values()
            if e.kind is EvidenceKind.RUNBOOK and cause.value in e.attributes.get("applies_to", [])
        ]
        cited.extend(runbooks[:1])
    else:
        for state in sorted(board.states, key=lambda s: -s.score)[:2]:
            cited.extend(i for i in state.supporting[:2] if i not in cited)
        cited.extend(g for g in board.gaps if g not in cited)

    service = root_service_for(cause, signals, evidence) if cause is not C.UNKNOWN else None
    team = SERVICES[service].owner_team if service in SERVICES else "the owning team"
    remediation = [
        RemediationProposal(
            action_type=t,
            description=d.format(svc=service or brief.primary_service, team=team),
            risk=risk,
            evidence_ids=cited[:3],
        )
        for t, d, risk in _REMEDIATION.get(cause, [])
    ]
    recent = [
        e
        for e in evidence.values()
        if e.kind is EvidenceKind.DEPLOYMENT
        and e.service == service
        and 0 <= float(e.attributes.get("minutes_before_symptom", 999)) <= 60
    ]
    if recent and cause in (C.DB_POOL_EXHAUSTION, C.CONFIG_REGRESSION):
        dep = recent[-1]
        remediation.insert(
            0,
            RemediationProposal(
                action_type=R.ROLLBACK_DEPLOYMENT,
                description=f"Roll back {dep.service} {dep.attributes.get('version')} (deployed "
                f"{float(dep.attributes.get('minutes_before_symptom', 0)):g} min before the symptom alert).",
                risk="Check for schema or data migrations before rolling back.",
                evidence_ids=[dep.evidence_id],
            ),
        )
        if dep.evidence_id not in cited:
            cited.append(dep.evidence_id)
    if cause is C.UNKNOWN:
        remediation.append(
            RemediationProposal(
                action_type=R.ESCALATE_TO_OWNER,
                description=f"Share the evidence board with {SERVICES[brief.primary_service].owner_team} and decide on "
                "next diagnostics together.",
                evidence_ids=cited[:3],
            )
        )

    top = sorted(board.states, key=lambda s: -s.score)
    summary_bits = (
        [s for sig in strongest_signals(signals, cause) for s in [sig.description]][:4]
        if cause is not C.UNKNOWN
        else []
    )
    if cause is C.UNKNOWN:
        summary = (
            "Evidence does not single out a root cause. Leading hypotheses: "
            + ", ".join(f"{s.hypothesis.value} (score {s.score})" for s in top[:2])
            + (f". Missing telemetry: {', '.join(board.gaps)}" if board.gaps else "")
            + "."
        )
    else:
        summary = f"{cause.value} in {service or 'the affected path'}: " + "; ".join(summary_bits) + "."

    hypotheses = [
        HypothesisAssessment(
            hypothesis=s.hypothesis,
            status=s.status,
            note=f"board score {s.score}",
            evidence_ids=(s.supporting or s.refuting)[:4],
        )
        for s in board.states
    ]
    limitations = [f"Drafted by the {planner_label} from deterministic analyzer output, not by a language model."]
    runner = top[1] if len(top) > 1 else None
    if cause is not C.UNKNOWN and runner is not None and runner.score > 0:
        limitations.append(
            f"Competing hypothesis {runner.hypothesis.value} has partial support (score {runner.score})."
        )
    return ReportDraft(
        symptoms=[brief.reported_symptom, *(f"{a.name} on {a.service} ({a.metric})" for a in brief.alerts)][:8],
        root_cause=cause,
        root_cause_service=service,
        root_cause_summary=summary[:1200],
        evidence_ids=cited[:20],
        hypotheses=hypotheses,
        remediation=remediation[:5],
        limitations=limitations,
        next_checks=["Confirm the fix with the same metrics after approval."]
        if cause is not C.UNKNOWN
        else ["Restore missing telemetry or add the metric that separates the leading hypotheses."],
    )
