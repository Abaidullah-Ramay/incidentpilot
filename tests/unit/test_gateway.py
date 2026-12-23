"""Tool gateway: allowlist, validation, case scope, bounded output, normalisation and duplicate handling."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import pytest

from incidentpilot.data.generator import iso
from incidentpilot.domain.models import EvidenceKind
from incidentpilot.tools.gateway import MAX_LOG_LINES_RETURNED, MAX_METRIC_POINTS_RETURNED, ToolGateway
from incidentpilot.tools.schemas import TOOL_ARG_MODELS, anthropic_tool_definitions

GW = Callable[[str], ToolGateway]
P = {"purpose": "test call", "hypothesis": "triage"}


def test_exactly_five_read_only_tools_are_registered() -> None:
    assert set(TOOL_ARG_MODELS) == {
        "query_logs",
        "query_metrics",
        "list_deployments",
        "get_service_dependencies",
        "read_runbook",
    }
    assert frozenset(TOOL_ARG_MODELS) == ToolGateway.TOOL_NAMES
    names = {t["name"] for t in anthropic_tool_definitions()}
    assert names == set(TOOL_ARG_MODELS)
    for forbidden in ("shell", "exec", "restart", "delete", "write", "update", "scale", "rollback"):
        assert not any(forbidden in n for n in names)


@pytest.mark.parametrize("tool", ["run_shell", "restart_service", "rollback_deployment", "QUERY_LOGS", ""])
def test_unknown_tools_are_rejected(gateway_for: GW, tool: str) -> None:
    record = gateway_for("INC-2401").execute(tool, {**P, "command": "rm -rf /"})
    assert record.status == "rejected"
    assert record.error_code == "tool_not_allowed"
    assert record.evidence_ids == []


def test_extra_arguments_such_as_case_id_are_rejected(gateway_for: GW) -> None:
    record = gateway_for("INC-2401").execute("query_logs", {**P, "service": "checkout-api", "case_id": "INC-2405"})
    assert record.status == "rejected"
    assert record.error_code == "invalid_arguments"
    assert "case_id" in record.result["error"]


def test_purpose_and_hypothesis_are_required(gateway_for: GW) -> None:
    record = gateway_for("INC-2401").execute("query_logs", {"service": "checkout-api"})
    assert record.error_code == "invalid_arguments"


def test_service_outside_the_map_is_rejected(gateway_for: GW) -> None:
    record = gateway_for("INC-2401").execute("query_logs", {**P, "service": "billing-api"})
    assert record.error_code == "out_of_scope_service"


def test_time_window_outside_the_case_is_rejected(gateway_for: GW) -> None:
    gw = gateway_for("INC-2401")
    other_case_start = gw.brief.window_start + timedelta(days=4)  # where another incident's data lives
    record = gw.execute(
        "query_logs",
        {
            **P,
            "service": "checkout-api",
            "start": iso(other_case_start),
            "end": iso(other_case_start + timedelta(minutes=30)),
        },
    )
    assert record.error_code == "out_of_scope_window"


def test_reversed_and_naive_windows_are_rejected(gateway_for: GW) -> None:
    gw = gateway_for("INC-2401")
    start, end = gw.brief.window_start + timedelta(minutes=30), gw.brief.window_start + timedelta(minutes=10)
    assert (
        gw.execute("query_logs", {**P, "service": "checkout-api", "start": iso(start), "end": iso(end)}).error_code
        == "invalid_arguments"
    )
    naive = (gw.brief.window_start + timedelta(minutes=5)).replace(tzinfo=None).isoformat()
    assert (
        gw.execute("query_metrics", {**P, "service": "checkout-api", "metric": "error_rate", "start": naive}).error_code
        == "invalid_arguments"
    )


def test_queries_only_return_this_cases_data(gateway_for: GW) -> None:
    gw = gateway_for("INC-2405")
    gw.execute("query_logs", {**P, "service": "payments-api", "levels": ["ERROR", "WARN", "INFO"], "limit": 50})
    gw.execute("list_deployments", P)
    gw.execute("query_metrics", {**P, "service": "payments-api", "metric": "error_rate"})
    case_specific = [
        e for e in gw.evidence.values() if e.kind in (EvidenceKind.LOG, EvidenceKind.METRIC, EvidenceKind.DEPLOYMENT)
    ]
    assert case_specific
    assert all(":INC-2405:" in e.evidence_id for e in case_specific)


def test_unknown_metric_lists_available_metrics(gateway_for: GW) -> None:
    record = gateway_for("INC-2401").execute("query_metrics", {**P, "service": "checkout-api", "metric": "disk_io"})
    assert record.error_code == "unknown_metric"
    assert "db_pool_in_use" in record.result["error"]


def test_external_dependency_has_no_telemetry(gateway_for: GW) -> None:
    gw = gateway_for("INC-2403")
    assert (
        gw.execute("query_metrics", {**P, "service": "fraud-partner", "metric": "latency_p99_ms"}).error_code
        == "no_telemetry"
    )
    assert gw.execute("query_logs", {**P, "service": "fraud-partner"}).error_code == "no_telemetry"


def test_metric_summary_reports_saturation(gateway_for: GW) -> None:
    record = gateway_for("INC-2401").execute(
        "query_metrics", {**P, "service": "checkout-api", "metric": "db_pool_in_use"}
    )
    assert record.status == "ok"
    stats = record.result["stats"]
    assert stats["utilisation"] == pytest.approx(1.0)
    assert stats["capacity"] == 40
    assert len(record.result["points"]) <= MAX_METRIC_POINTS_RETURNED
    assert record.evidence_ids == ["met:INC-2401:checkout-api:db_pool_in_use"]


def test_telemetry_gap_becomes_citable_evidence(gateway_for: GW) -> None:
    record = gateway_for("INC-2411").execute(
        "query_metrics", {**P, "service": "checkout-api", "metric": "db_pool_in_use"}
    )
    assert "gap:INC-2411:checkout-api:db_pool_in_use" in record.evidence_ids
    assert record.result["telemetry_gap"]


def test_no_deployments_is_recorded_as_evidence(gateway_for: GW) -> None:
    record = gateway_for("INC-2408").execute("list_deployments", P)
    assert record.evidence_ids == ["nodep:INC-2408:all"]


def test_log_results_are_bounded_and_grouped(gateway_for: GW) -> None:
    record = gateway_for("INC-2401").execute("query_logs", {**P, "service": "checkout-api", "limit": 50})
    assert record.result["total_matches"] > MAX_LOG_LINES_RETURNED
    assert len(record.result["lines"]) <= MAX_LOG_LINES_RETURNED
    assert record.result["patterns"][0]["count"] >= record.result["patterns"][-1]["count"]


def test_like_wildcards_in_contains_are_literal(gateway_for: GW) -> None:
    gw = gateway_for("INC-2401")
    assert gw.execute("query_logs", {**P, "service": "checkout-api", "contains": "%%"}).result["total_matches"] == 0
    assert gw.execute("query_logs", {**P, "service": "checkout-api", "contains": "pool"}).result["total_matches"] > 0


def test_duplicate_calls_are_not_re_executed(gateway_for: GW) -> None:
    gw = gateway_for("INC-2401")
    first = gw.execute("query_metrics", {**P, "service": "checkout-api", "metric": "error_rate"})
    second = gw.execute(
        "query_metrics",
        {
            "purpose": "different words",
            "hypothesis": "config_regression",
            "service": "checkout-api",
            "metric": "error_rate",
        },
    )
    assert first.status == "ok"
    assert second.status == "duplicate"
    assert second.new_evidence_ids == []
    assert second.evidence_ids == first.evidence_ids


def test_oversized_arguments_are_rejected(gateway_for: GW) -> None:
    record = gateway_for("INC-2401").execute("query_logs", {**P, "service": "checkout-api", "contains": "x" * 5000})
    assert record.error_code == "args_too_large"


def test_unknown_runbook_is_rejected(gateway_for: GW) -> None:
    assert (
        gateway_for("INC-2401").execute("read_runbook", {**P, "runbook_id": "rb:etc-passwd"}).error_code
        == "unknown_runbook"
    )
    assert (
        gateway_for("INC-2401").execute("read_runbook", {**P, "runbook_id": "../../etc/passwd"}).error_code
        == "invalid_arguments"
    )
