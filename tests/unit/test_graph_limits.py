"""Bounded execution: budget, duplicates, no-progress, deadline, cost cap and planner failure all terminate."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from incidentpilot.domain.models import ReportDraft, RootCause, StopReason
from incidentpilot.orchestration.graph import MAX_FINAL_ATTEMPTS, run_investigation
from incidentpilot.orchestration.planner import PlannerDecision, PlannerView, ToolRequest, UsageStats
from incidentpilot.tools.gateway import ToolCallRecord

P = {"purpose": "probe", "hypothesis": "triage"}
METRICS = ["error_rate", "latency_p99_ms", "request_rate", "cpu_pct", "db_pool_in_use", "db_pool_wait_ms"]


class Greedy:
    """Never stops on its own; ignores the 'please report' signal. Tests that the graph stops it anyway."""

    kind = "test"
    label = "greedy test planner"

    def __init__(self, requests: Callable[[int], list[ToolRequest]], usage: UsageStats | None = None) -> None:
        self._requests = requests
        self.decide_calls = 0
        self.forced_calls = 0
        self._usage = usage or UsageStats()

    def decide(self, view: PlannerView) -> PlannerDecision:
        self.decide_calls += 1
        self.forced_calls += int(view.force_report)
        return PlannerDecision("tools", self._requests(self.decide_calls))

    def observe(self, results: list[tuple[ToolRequest, ToolCallRecord]]) -> None:
        return None

    def usage(self) -> UsageStats:
        return self._usage


def distinct(i: int) -> list[ToolRequest]:
    svc = ["checkout-api", "payments-api", "inventory-api", "search-api", "edge-gateway"][i % 5]
    return [ToolRequest("query_metrics", {**P, "service": svc, "metric": METRICS[(i // 5) % len(METRICS)]})]


def test_budget_is_never_exceeded_even_by_a_greedy_planner(make_context: Callable[..., Any]) -> None:
    planner = Greedy(distinct)
    ctx, log = make_context("INC-2401", planner, max_tool_calls=5)
    report = run_investigation(ctx)
    executed = [c for c in ctx.gateway.calls if c.error_code != "budget_exhausted"]
    assert len(executed) == 5
    assert report.stop_reason is StopReason.BUDGET_EXHAUSTED
    assert planner.forced_calls == MAX_FINAL_ATTEMPTS  # one nudge per attempt, then the graph gives up
    assert report.root_cause is RootCause.UNKNOWN  # guardrail fallback report
    assert log.of("limit_reached")[0]["reason"] == "budget_exhausted"


def test_parallel_requests_beyond_budget_are_refused(make_context: Callable[..., Any]) -> None:
    batch = [ToolRequest("query_metrics", {**P, "service": "checkout-api", "metric": m}) for m in METRICS]
    planner = Greedy(lambda i: batch)
    ctx, _ = make_context("INC-2401", planner, max_tool_calls=3)
    run_investigation(ctx)
    statuses = [c.error_code for c in ctx.gateway.calls]
    assert statuses[:3] == [None, None, None]
    assert set(statuses[3:]) == {"budget_exhausted"}


def test_repeated_identical_calls_stop_the_run(make_context: Callable[..., Any]) -> None:
    same = [ToolRequest("query_metrics", {**P, "service": "checkout-api", "metric": "error_rate"})]
    ctx, _ = make_context("INC-2401", Greedy(lambda i: same), max_tool_calls=20, max_duplicate_calls=2)
    report = run_investigation(ctx)
    assert report.stop_reason is StopReason.REPEATED_CALLS
    assert len([c for c in ctx.gateway.calls if c.status == "duplicate"]) == 3


def test_no_progress_stops_the_run(make_context: Callable[..., Any]) -> None:
    bad = [ToolRequest("query_logs", {**P, "service": "not-a-service"})]
    ctx, _ = make_context(
        "INC-2401", Greedy(lambda i: bad), max_tool_calls=20, max_duplicate_calls=10, max_no_progress_calls=3
    )
    report = run_investigation(ctx)
    assert report.stop_reason is StopReason.NO_PROGRESS
    assert len(ctx.gateway.calls) <= 3 + MAX_FINAL_ATTEMPTS


def test_deadline_stops_without_another_planner_call(make_context: Callable[..., Any]) -> None:
    now = [0.0]

    def clock() -> float:
        now[0] += 10.0  # every read advances 10 "seconds"
        return now[0]

    planner = Greedy(distinct)
    ctx, _ = make_context("INC-2401", planner, max_tool_calls=40, deadline_seconds=35, clock=clock)
    report = run_investigation(ctx)
    assert report.stop_reason is StopReason.DEADLINE
    assert planner.forced_calls == 0
    assert planner.decide_calls <= 3


def test_cost_cap_stops_without_another_planner_call(make_context: Callable[..., Any]) -> None:
    usage = UsageStats(provider_calls=1, input_tokens=10, cost_usd=0.0)
    planner = Greedy(distinct, usage)

    def spend(i: int) -> list[ToolRequest]:
        usage.cost_usd = 0.4 * i  # each step "costs" 40 cents
        return distinct(i)

    planner._requests = spend
    ctx, log = make_context("INC-2401", planner, max_tool_calls=40, max_run_cost_usd=1.0)
    report = run_investigation(ctx)
    assert report.stop_reason is StopReason.COST_LIMIT
    assert planner.decide_calls == 3
    assert log.of("limit_reached")[-1]["usage"]["cost_usd"] >= 1.0


def test_token_cap_stops_the_run(make_context: Callable[..., Any]) -> None:
    planner = Greedy(distinct, UsageStats(input_tokens=500_000))
    ctx, _ = make_context("INC-2401", planner, max_run_tokens=100_000)
    assert run_investigation(ctx).stop_reason is StopReason.COST_LIMIT
    assert planner.decide_calls == 0


class GivesUp(Greedy):
    def decide(self, view: PlannerView) -> PlannerDecision:
        if self.decide_calls >= 1:
            return PlannerDecision("give_up", note="provider error", stop_reason=StopReason.PROVIDER_REFUSAL)
        return super().decide(view)


def test_planner_failure_produces_a_guardrail_report(make_context: Callable[..., Any]) -> None:
    ctx, log = make_context("INC-2401", GivesUp(distinct))
    report = run_investigation(ctx)
    assert report.stop_reason is StopReason.PROVIDER_REFUSAL
    assert report.root_cause is RootCause.UNKNOWN
    assert any("declined" in lim or "guardrails" in lim for lim in report.limitations)
    assert log.of("report") and log.of("evidence")


class SubmitsImmediately(Greedy):
    def decide(self, view: PlannerView) -> PlannerDecision:
        return PlannerDecision("report", draft=ReportDraft(root_cause=RootCause.UNKNOWN, root_cause_summary="none"))


def test_events_record_run_lifecycle(make_context: Callable[..., Any]) -> None:
    ctx, log = make_context("INC-2401", SubmitsImmediately(distinct))
    report = run_investigation(ctx)
    assert report.stop_reason is StopReason.SUBMITTED
    types = [t for t, _ in log.events]
    assert types[0] == "run_started" and types[-1] == "report"
    assert log.of("run_started")[0]["recursion_limit"] > 0
