"""Report validation: citation scoping, claim downgrades, computed confidence, advisory remediation."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from pydantic import ValidationError

from incidentpilot.domain.models import (
    ConfidenceLevel,
    RemediationProposal,
    RemediationType,
    ReportDraft,
    RootCause,
    StopReason,
)
from incidentpilot.domain.report_policy import validate_report
from incidentpilot.domain.signals import AnalysisContext, analyze, assess
from incidentpilot.tools.gateway import ToolGateway

P = {"purpose": "test", "hypothesis": "triage"}


def collect(gw: ToolGateway, calls: list[tuple[str, dict[str, object]]]) -> None:
    for tool, args in calls:
        assert gw.execute(tool, {**P, **args}).status == "ok"


def validate(gw: ToolGateway, draft: ReportDraft, stop: StopReason = StopReason.SUBMITTED):  # type: ignore[no-untyped-def]
    signals = analyze(gw.evidence.values(), AnalysisContext(gw.case_id, gw.brief.primary_service, gw.symptom_at))
    return validate_report(draft, gw.brief, gw.evidence, signals, assess(signals), stop)


POOL_CALLS: list[tuple[str, dict[str, object]]] = [
    ("query_metrics", {"service": "checkout-api", "metric": "db_pool_in_use"}),
    ("query_metrics", {"service": "checkout-api", "metric": "db_pool_wait_ms"}),
    ("query_metrics", {"service": "checkout-api", "metric": "error_rate"}),
    ("query_logs", {"service": "checkout-api", "contains": "timeout acquiring"}),
]


def test_fabricated_and_cross_case_citations_are_removed(gateway_for: Callable[[str], ToolGateway]) -> None:
    gw = gateway_for("INC-2401")
    collect(gw, POOL_CALLS)
    real = "met:INC-2401:checkout-api:db_pool_in_use"
    draft = ReportDraft(
        root_cause=RootCause.DB_POOL_EXHAUSTION,
        root_cause_summary="pool",
        evidence_ids=[real, "log:INC-2405:0001", "met:INC-2401:orders-db:made_up", real],
    )
    report = validate(gw, draft)
    assert report.evidence_ids == [real]
    flag = next(f for f in report.guardrail_flags if f.code == "invalid_citation")
    assert "2 citation(s)" in flag.message


def test_claim_without_valid_citations_becomes_unknown(gateway_for: Callable[[str], ToolGateway]) -> None:
    gw = gateway_for("INC-2401")
    collect(gw, POOL_CALLS)
    report = validate(
        gw,
        ReportDraft(root_cause=RootCause.SLOW_UPSTREAM, root_cause_summary="guess", evidence_ids=["log:INC-9999:0001"]),
    )
    assert report.root_cause is RootCause.UNKNOWN
    assert report.planner_root_cause is RootCause.SLOW_UPSTREAM
    assert {"unsupported_claim", "invalid_citation"} <= {f.code for f in report.guardrail_flags}
    assert report.remediation[0].action_type is RemediationType.GATHER_MORE_DATA


def test_claim_contradicted_by_evidence_becomes_unknown(gateway_for: Callable[[str], ToolGateway]) -> None:
    gw = gateway_for("INC-2401")
    collect(gw, POOL_CALLS)
    # checkout errors hit 18%: the board refutes "false alarm" even though the citation itself is real.
    report = validate(
        gw,
        ReportDraft(
            root_cause=RootCause.FALSE_ALARM,
            root_cause_summary="noise",
            evidence_ids=["met:INC-2401:checkout-api:error_rate"],
        ),
    )
    assert report.root_cause is RootCause.UNKNOWN
    assert any(f.code == "contradicted_claim" for f in report.guardrail_flags)
    assert report.root_cause_summary.startswith("Guardrail override")


def test_supported_claim_gets_computed_high_confidence(gateway_for: Callable[[str], ToolGateway]) -> None:
    gw = gateway_for("INC-2401")
    collect(gw, POOL_CALLS)
    log_id = next(i for i in gw.evidence if i.startswith("log:"))
    report = validate(
        gw,
        ReportDraft(
            root_cause=RootCause.DB_POOL_EXHAUSTION,
            root_cause_service="checkout-api",
            root_cause_summary="pool",
            evidence_ids=["met:INC-2401:checkout-api:db_pool_in_use", log_id],
        ),
    )
    assert report.root_cause is RootCause.DB_POOL_EXHAUSTION
    assert report.confidence is ConfidenceLevel.HIGH
    assert report.handoff["owner_team"] == "checkout"
    assert report.guardrail_flags == []


def test_uncorroborated_claim_is_kept_but_low_confidence(gateway_for: Callable[[str], ToolGateway]) -> None:
    gw = gateway_for("INC-2401")
    collect(gw, [("list_deployments", {})])
    report = validate(
        gw, ReportDraft(root_cause=RootCause.QUEUE_BACKLOG, root_cause_summary="hunch", evidence_ids=["dep:INC-2401:1"])
    )
    assert report.root_cause is RootCause.QUEUE_BACKLOG
    assert report.confidence is ConfidenceLevel.LOW
    assert any(f.code == "not_corroborated" for f in report.guardrail_flags)


def test_unknown_service_is_cleared(gateway_for: Callable[[str], ToolGateway]) -> None:
    gw = gateway_for("INC-2401")
    collect(gw, POOL_CALLS)
    report = validate(
        gw,
        ReportDraft(
            root_cause=RootCause.DB_POOL_EXHAUSTION,
            root_cause_service="mainframe",
            root_cause_summary="pool",
            evidence_ids=["met:INC-2401:checkout-api:db_pool_in_use"],
        ),
    )
    assert report.root_cause_service is None
    assert any(f.code == "unknown_service" for f in report.guardrail_flags)


def test_stop_reason_is_reported_as_a_limitation(gateway_for: Callable[[str], ToolGateway]) -> None:
    gw = gateway_for("INC-2411")
    collect(gw, [("query_metrics", {"service": "checkout-api", "metric": "db_pool_in_use"})])
    report = validate(
        gw, ReportDraft(root_cause=RootCause.UNKNOWN, root_cause_summary="unclear"), StopReason.BUDGET_EXHAUSTED
    )
    assert any("budget" in lim for lim in report.limitations)
    assert any("Telemetry gap" in lim for lim in report.limitations)
    assert report.confidence is ConfidenceLevel.LOW


def test_remediation_cannot_be_marked_as_not_needing_approval() -> None:
    with pytest.raises(ValidationError):
        RemediationProposal(action_type=RemediationType.ROLLBACK_DEPLOYMENT, description="x", requires_approval=False)  # type: ignore[arg-type]


def test_report_draft_rejects_unexpected_fields() -> None:
    with pytest.raises(ValidationError):
        ReportDraft.model_validate({"root_cause": "unknown", "root_cause_summary": "x", "executed_actions": ["rm"]})
