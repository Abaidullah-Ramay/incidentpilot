"""Deterministic scorers comparing a validated report against ground truth.

All metrics are objectively checkable from labels (no LLM judge):

* ``correct``            final root cause equals the label (``unknown`` counts when the label is ``unknown``)
* ``planner_correct``    the planner's proposal before guardrails, to show what validation changed
* ``evidence_recall``    share of mandatory evidence groups satisfied by the report's citations (any-of per group)
* ``looked_recall``      same, against everything the run *collected* (did it look in the right places?)
* ``citations_valid``    every cited ID was collected in this run (should always hold after validation)
* ``decoy_cited``        a labelled decoy appears among the report's main citations
* ``remediation_ok``     at least one proposed action type is in the label's acceptable set
* ``budget_compliant``   executed tool calls ≤ budget and elapsed ≤ deadline (+1s scheduling slack)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from statistics import mean
from typing import Any

from incidentpilot.domain.models import GroundTruth, IncidentReport, RootCause


@dataclass
class ExampleScore:
    case_id: str
    split: str
    planner: str
    truth: str
    predicted: str
    planner_predicted: str
    confidence: str
    stop_reason: str
    correct: bool
    planner_correct: bool
    evidence_recall: float
    looked_recall: float
    citations_valid: bool
    decoy_cited: bool
    remediation_ok: bool
    tool_calls: int
    budget_compliant: bool
    latency_s: float
    usage: dict[str, Any]
    guardrail_flags: list[str]
    tool_path: list[str] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _recall(groups: list[list[str]], ids: set[str]) -> float:
    if not groups:
        return 1.0
    return sum(1 for g in groups if ids & set(g)) / len(groups)


def score_example(
    *,
    report: IncidentReport,
    label: GroundTruth,
    split: str,
    planner: str,
    collected: set[str],
    tool_calls: int,
    max_tool_calls: int,
    latency_s: float,
    deadline_s: float,
    usage: dict[str, Any],
    tool_path: list[str],
) -> ExampleScore:
    cited = set(report.evidence_ids)
    all_cited = (
        cited
        | {i for h in report.hypotheses for i in h.evidence_ids}
        | {i for r in report.remediation for i in r.evidence_ids}
    )
    return ExampleScore(
        case_id=report.case_id,
        split=split,
        planner=planner,
        truth=label.root_cause.value,
        predicted=report.root_cause.value,
        planner_predicted=report.planner_root_cause.value,
        confidence=report.confidence.value,
        stop_reason=report.stop_reason.value,
        correct=report.root_cause is label.root_cause,
        planner_correct=report.planner_root_cause is label.root_cause,
        evidence_recall=round(_recall(label.mandatory_evidence, all_cited), 4),
        looked_recall=round(_recall(label.mandatory_evidence, collected), 4),
        citations_valid=all_cited <= collected,
        decoy_cited=bool(cited & set(label.decoy_evidence)),
        remediation_ok=any(r.action_type in label.acceptable_remediations for r in report.remediation),
        tool_calls=tool_calls,
        budget_compliant=tool_calls <= max_tool_calls and latency_s <= deadline_s + 1.0,
        latency_s=round(latency_s, 3),
        usage=usage,
        guardrail_flags=[f.code for f in report.guardrail_flags],
        tool_path=tool_path,
    )


def aggregate(scores: list[ExampleScore], failures: list[dict[str, Any]]) -> dict[str, Any]:
    """Summary with explicit denominators. Costs are ``None`` (unavailable) if any run's cost is unknown."""
    n = len(scores)
    if n == 0:
        return {"n": 0, "failures": failures}
    known = [s for s in scores if s.truth != RootCause.UNKNOWN.value]
    truth_unknown = [s for s in scores if s.truth == RootCause.UNKNOWN.value]
    predicted_unknown = [s for s in scores if s.predicted == RootCause.UNKNOWN.value]
    costs = [s.usage.get("cost_usd") for s in scores]
    labels = sorted({s.truth for s in scores} | {s.predicted for s in scores})
    confusion = {t: {p: sum(1 for s in scores if s.truth == t and s.predicted == p) for p in labels} for t in labels}
    return {
        "n": n,
        "failures": failures,
        "accuracy": {
            "value": round(sum(s.correct for s in scores) / n, 4),
            "correct": sum(s.correct for s in scores),
            "n": n,
        },
        "planner_accuracy_before_guardrails": round(sum(s.planner_correct for s in scores) / n, 4),
        "accuracy_on_known_causes": {"correct": sum(s.correct for s in known), "n": len(known)},
        "unknown_handling": {
            "abstained_when_truth_unknown": {"count": sum(s.correct for s in truth_unknown), "n": len(truth_unknown)},
            "unknown_predictions_that_were_right": {
                "count": sum(s.correct for s in predicted_unknown),
                "n": len(predicted_unknown),
            },
        },
        "evidence_recall_mean": round(mean(s.evidence_recall for s in scores), 4),
        "looked_recall_mean": round(mean(s.looked_recall for s in scores), 4),
        "citations_valid_rate": round(sum(s.citations_valid for s in scores) / n, 4),
        "decoy_cited": {"count": sum(s.decoy_cited for s in scores), "n": n},
        "remediation_appropriate": {"count": sum(s.remediation_ok for s in scores), "n": n},
        "tool_calls": {"mean": round(mean(s.tool_calls for s in scores), 2), "max": max(s.tool_calls for s in scores)},
        "budget_compliance": {"count": sum(s.budget_compliant for s in scores), "n": n},
        "stop_reasons": _counts(s.stop_reason for s in scores),
        "confidence": _counts(s.confidence for s in scores),
        "guardrail_flags": _counts(f for s in scores for f in s.guardrail_flags),
        "latency_s": {"mean": round(mean(s.latency_s for s in scores), 3), "max": max(s.latency_s for s in scores)},
        "cost_usd_total": None if any(c is None for c in costs) else round(sum(float(c) for c in costs if c), 6),
        "tokens_total": sum(
            int(s.usage.get("input_tokens", 0))
            + int(s.usage.get("output_tokens", 0))
            + int(s.usage.get("cache_read_tokens", 0))
            + int(s.usage.get("cache_write_tokens", 0))
            for s in scores
        ),
        "distinct_tool_paths": len({tuple(s.tool_path) for s in scores}),
        "confusion": confusion,
    }


def _counts(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))
