"""Turn an untrusted ``ReportDraft`` into a validated ``IncidentReport``.

Invariants enforced here (unit-tested in tests/unit/test_report_policy.py):

* Every citation in the final report refers to evidence collected in *this* run (hence this case). Others are removed
  and flagged.
* A concrete root cause survives only if it cites at least one collected item **and** the deterministic board does
  not refute it. Otherwise the report says ``unknown`` and explains why.
* Confidence is computed from the board (score, margin, telemetry gaps) and citation diversity — never copied from
  the planner.
* Remediation is advisory: every item requires approval; an ``unknown`` report always carries a data-gathering step.
"""

from __future__ import annotations

from incidentpilot.data.topology import SERVICES
from incidentpilot.domain.models import (
    CaseBrief,
    ConfidenceLevel,
    Evidence,
    GuardrailFlag,
    HypothesisAssessment,
    IncidentReport,
    RemediationProposal,
    RemediationType,
    ReportDraft,
    RootCause,
    Signal,
    StopReason,
)
from incidentpilot.domain.signals import SUPPORTED_AT, BoardAssessment, strongest_signals

_STOP_LIMITATIONS = {
    StopReason.BUDGET_EXHAUSTED: "Investigation stopped at the tool-call budget; some checks may not have run.",
    StopReason.DEADLINE: "Investigation stopped at the wall-clock deadline; some checks may not have run.",
    StopReason.NO_PROGRESS: "Investigation stopped because recent tool calls produced no new evidence.",
    StopReason.REPEATED_CALLS: "Investigation stopped after repeated identical tool calls.",
    StopReason.COST_LIMIT: "Investigation stopped at the per-run token/cost limit.",
    StopReason.PLANNER_FAILED: "The planner did not produce a valid report; this report was assembled by guardrails.",
    StopReason.PROVIDER_REFUSAL: "The model provider declined the request; this report was assembled by guardrails.",
}


def validate_report(
    draft: ReportDraft,
    brief: CaseBrief,
    evidence: dict[str, Evidence],
    signals: list[Signal],
    board: BoardAssessment,
    stop_reason: StopReason,
) -> IncidentReport:
    flags: list[GuardrailFlag] = []
    invalid: set[str] = set()

    def keep(ids: list[str]) -> list[str]:
        out: list[str] = []
        for i in ids:
            if i in evidence:
                if i not in out:
                    out.append(i)
            else:
                invalid.add(i)
        return out

    cited = keep(draft.evidence_ids)
    hypotheses = [h.model_copy(update={"evidence_ids": keep(h.evidence_ids)}) for h in draft.hypotheses]
    remediation = [r.model_copy(update={"evidence_ids": keep(r.evidence_ids)}) for r in draft.remediation]

    root_cause = draft.root_cause
    root_service = draft.root_cause_service
    if root_service is not None and root_service not in brief.services:
        flags.append(
            GuardrailFlag(
                code="unknown_service",
                message=f"root-cause service '{root_service}' is not in the service map; cleared",
            )
        )
        root_service = None

    if root_cause is not RootCause.UNKNOWN:
        state = board.state(root_cause)
        if not cited:
            flags.append(
                GuardrailFlag(
                    code="unsupported_claim",
                    message=f"'{root_cause.value}' was claimed without any valid citation; downgraded to unknown",
                )
            )
            root_cause = RootCause.UNKNOWN
        elif state is not None and state.score <= -1:
            flags.append(
                GuardrailFlag(
                    code="contradicted_claim",
                    message=f"'{root_cause.value}' is contradicted by "
                    f"collected evidence (board score {state.score}); downgraded to unknown",
                )
            )
            root_cause = RootCause.UNKNOWN

    if invalid:
        shown = ", ".join(sorted(invalid)[:6])
        flags.append(
            GuardrailFlag(
                code="invalid_citation",
                message=f"removed {len(invalid)} citation(s) not collected in this run: {shown}",
            )
        )

    confidence, rationale = _confidence(root_cause, cited, evidence, board, flags)

    if root_cause is RootCause.UNKNOWN:
        root_service = None
        types = {r.action_type for r in remediation}
        if RemediationType.GATHER_MORE_DATA not in types:
            remediation.insert(
                0,
                RemediationProposal(
                    action_type=RemediationType.GATHER_MORE_DATA,
                    description="Collect the missing evidence listed under limitations before choosing a fix.",
                    evidence_ids=board.gaps[:4],
                ),
            )
        remediation = remediation[:5]

    if not hypotheses:
        hypotheses = [
            HypothesisAssessment(
                hypothesis=s.hypothesis,
                status=s.status,
                evidence_ids=(s.supporting or s.refuting)[:6],
                note=f"board score {s.score}",
            )
            for s in board.states
        ]

    limitations = list(draft.limitations)
    if stop_reason in _STOP_LIMITATIONS:
        limitations.append(_STOP_LIMITATIONS[stop_reason])
    for gap in board.gaps:
        limitations.append(f"Telemetry gap: {evidence[gap].summary}" if gap in evidence else f"Telemetry gap: {gap}")

    owner_service = root_service or brief.primary_service
    owner_team = SERVICES[owner_service].owner_team if owner_service in SERVICES else "unknown"
    symptoms = draft.symptoms or [brief.reported_symptom, *(f"Alert {a.name}: {a.description}" for a in brief.alerts)]

    summary = draft.root_cause_summary
    if root_cause is not draft.root_cause:
        summary = (
            f"Guardrail override — the planner proposed '{draft.root_cause.value}', which the collected "
            f"evidence does not support. Planner summary: {draft.root_cause_summary}"
        )

    return IncidentReport(
        case_id=brief.case_id,
        symptoms=symptoms[:8],
        root_cause=root_cause,
        root_cause_service=root_service,
        root_cause_summary=summary,
        evidence_ids=cited,
        hypotheses=hypotheses,
        confidence=confidence,
        confidence_rationale=rationale,
        remediation=remediation,
        limitations=limitations[:12],
        handoff={
            "owner_team": owner_team,
            "service": owner_service,
            "next_checks": draft.next_checks,
            "review_required": True,
        },
        stop_reason=stop_reason,
        guardrail_flags=flags,
        planner_root_cause=draft.root_cause,
    )


def _confidence(
    root_cause: RootCause,
    cited: list[str],
    evidence: dict[str, Evidence],
    board: BoardAssessment,
    flags: list[GuardrailFlag],
) -> tuple[ConfidenceLevel, str]:
    leader = board.leader.value if board.leader else "none"
    if root_cause is RootCause.UNKNOWN:
        return ConfidenceLevel.LOW, (
            f"Root cause not determined. Evidence board leader: {leader} (score {board.leader_score}, runner-up "
            f"{board.runner_up_score}); a decisive call needs score ≥ 4 and a margin ≥ 2"
            + (f"; {len(board.gaps)} telemetry gap(s)" if board.gaps else "")
            + "."
        )
    state = board.state(root_cause)
    score = state.score if state else 0
    kinds = {evidence[i].kind for i in cited}
    if board.decisive and board.leader is root_cause and len(kinds) >= 2 and not board.gaps:
        return ConfidenceLevel.HIGH, (
            f"Deterministic analyzers rank {root_cause.value} first (score {score}, margin "
            f"{board.leader_score - board.runner_up_score}) and the report cites {len(kinds)} independent "
            "evidence kinds."
        )
    if score >= SUPPORTED_AT:
        return ConfidenceLevel.MEDIUM, (
            f"Analyzers support {root_cause.value} (score {score}) but it is not decisive"
            f"{' or there are telemetry gaps' if board.gaps else ''}"
            f"{'' if len(kinds) >= 2 else ', and citations cover a single evidence kind'}."
        )
    flags.append(
        GuardrailFlag(
            code="not_corroborated",
            message=f"'{root_cause.value}' is not corroborated by the "
            "deterministic analyzers; reviewer must verify before acting",
        )
    )
    return ConfidenceLevel.LOW, (
        f"The claim cites collected evidence, but the analyzers give {root_cause.value} a score of only {score}."
    )


def fallback_draft(brief: CaseBrief, signals: list[Signal], board: BoardAssessment, reason: str) -> ReportDraft:
    """Report assembled by guardrails when a planner fails to submit: always ``unknown``, cites what was found."""
    cited: list[str] = []
    if board.leader is not None:
        for s in strongest_signals(signals, board.leader, limit=4):
            cited.extend(s.evidence_ids[:2])
    return ReportDraft(
        symptoms=[brief.reported_symptom],
        root_cause=RootCause.UNKNOWN,
        root_cause_summary=f"No validated conclusion: {reason}. Strongest lead on the evidence board: "
        f"{board.leader.value if board.leader else 'none'} (score {board.leader_score}).",
        evidence_ids=cited[:10],
        remediation=[
            RemediationProposal(
                action_type=RemediationType.ESCALATE_TO_OWNER,
                description="Hand the collected evidence to the owning team for review.",
            )
        ],
        limitations=[reason],
    )
