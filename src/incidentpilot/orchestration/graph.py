"""LangGraph investigation loop: ``guard → plan → act → guard … → finalize``.

Control flow and limits live here, in application code:

* tool-call budget (attempts that reach the gateway, including rejected/duplicate ones),
* wall-clock deadline, per-run token and estimated-cost caps (checked before every planner step),
* duplicate-call cap and no-progress cap (consecutive steps that add no new evidence),
* a bounded number of "please submit now" attempts once a limit is hit,
* LangGraph's recursion limit as an independent backstop.

The graph state holds only plain, serialisable routing data; heavy objects (gateway, planner, evidence) live in a
per-run ``RunContext`` captured by the node closures.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph

from incidentpilot.domain.models import IncidentReport, ReportDraft, Signal, StopReason
from incidentpilot.domain.report_policy import fallback_draft, validate_report
from incidentpilot.domain.signals import AnalysisContext, BoardAssessment, analyze, assess
from incidentpilot.observability.events import EventSink
from incidentpilot.orchestration.planner import Planner, PlannerDecision, PlannerView, ToolRequest
from incidentpilot.tools.gateway import ToolCallRecord, ToolGateway

MAX_FINAL_ATTEMPTS = 2


@dataclass(frozen=True)
class RunLimits:
    max_tool_calls: int
    deadline_seconds: float
    max_duplicate_calls: int = 2
    max_no_progress_calls: int = 4
    max_run_tokens: int | None = None
    max_run_cost_usd: float | None = None


class GraphState(TypedDict):
    step: int
    tool_calls: int
    duplicates: int
    no_progress: int
    final_attempts: int
    force_reason: str
    stop_reason: str  # StopReason value, "" while running
    route: str


@dataclass
class RunContext:
    gateway: ToolGateway
    planner: Planner
    limits: RunLimits
    emit: EventSink
    clock: Callable[[], float] = time.monotonic
    started_at: float = 0.0
    signals: list[Signal] = field(default_factory=list)
    board: BoardAssessment | None = None
    pending: PlannerDecision | None = None
    draft: ReportDraft | None = None
    report: IncidentReport | None = None

    def __post_init__(self) -> None:
        self.started_at = self.clock()
        self.refresh_board()

    @property
    def elapsed(self) -> float:
        return self.clock() - self.started_at

    def refresh_board(self) -> None:
        b = self.gateway.brief
        self.signals = analyze(
            self.gateway.evidence.values(), AnalysisContext(b.case_id, b.primary_service, self.gateway.symptom_at)
        )
        self.board = assess(self.signals)


def _board_payload(board: BoardAssessment) -> dict[str, Any]:
    return {
        "leader": board.leader.value if board.leader else None,
        "decisive": board.decisive,
        "gaps": board.gaps,
        "hypotheses": [s.model_dump(mode="json") for s in board.states],
    }


def build_graph(ctx: RunContext) -> Any:
    limits = ctx.limits

    def guard(state: GraphState) -> dict[str, Any]:
        usage = ctx.planner.usage()
        hard_stop: StopReason | None = None
        if ctx.elapsed >= limits.deadline_seconds:
            hard_stop = StopReason.DEADLINE
        elif (limits.max_run_tokens is not None and usage.total_tokens >= limits.max_run_tokens) or (
            limits.max_run_cost_usd is not None
            and usage.cost_usd is not None
            and usage.cost_usd >= limits.max_run_cost_usd
        ):
            hard_stop = StopReason.COST_LIMIT
        if hard_stop is not None:
            # No further planner calls: they would spend more time/money past the limit.
            ctx.emit(
                "limit_reached",
                {"reason": hard_stop.value, "elapsed_s": round(ctx.elapsed, 2), "usage": usage.as_dict()},
            )
            return {"stop_reason": hard_stop.value, "route": "finalize"}

        soft: tuple[StopReason, str] | None = None
        if state["tool_calls"] >= limits.max_tool_calls:
            soft = (StopReason.BUDGET_EXHAUSTED, f"tool-call budget of {limits.max_tool_calls} used")
        elif state["duplicates"] > limits.max_duplicate_calls:
            soft = (StopReason.REPEATED_CALLS, f"{state['duplicates']} repeated identical calls")
        elif state["no_progress"] >= limits.max_no_progress_calls:
            soft = (StopReason.NO_PROGRESS, f"{state['no_progress']} consecutive steps added no new evidence")
        if soft is not None:
            if state["final_attempts"] >= MAX_FINAL_ATTEMPTS:
                return {"stop_reason": state["stop_reason"] or soft[0].value, "route": "finalize"}
            if not state["force_reason"]:
                ctx.emit("limit_reached", {"reason": soft[0].value, "detail": soft[1]})
            return {"force_reason": soft[1], "stop_reason": state["stop_reason"] or soft[0].value, "route": "plan"}
        return {"route": "plan"}

    def plan(state: GraphState) -> dict[str, Any]:
        assert ctx.board is not None
        forced = bool(state["force_reason"])
        view = PlannerView(
            brief=ctx.gateway.brief,
            evidence=dict(ctx.gateway.evidence),
            signals=list(ctx.signals),
            board=ctx.board,
            calls=list(ctx.gateway.calls),
            tool_calls_remaining=max(0, limits.max_tool_calls - state["tool_calls"]),
            force_report=forced,
            force_reason=state["force_reason"],
        )
        decision = ctx.planner.decide(view)
        update: dict[str, Any] = {"step": state["step"] + 1, "final_attempts": state["final_attempts"] + int(forced)}
        ctx.emit(
            "planner_decision",
            {
                "kind": decision.kind,
                "note": decision.note[:300],
                "forced": forced,
                "usage": ctx.planner.usage().as_dict(),
            },
        )
        if decision.kind == "report" and decision.draft is not None:
            ctx.draft = decision.draft
            return {**update, "stop_reason": state["stop_reason"] or StopReason.SUBMITTED.value, "route": "finalize"}
        if decision.kind == "give_up" or not decision.tool_requests:
            reason = decision.stop_reason or StopReason.PLANNER_FAILED
            return {**update, "stop_reason": reason.value, "route": "finalize"}
        if forced:
            # The planner was told to report but asked for more tools; refuse them so it gets the message.
            ctx.pending = decision
            return {**update, "route": "refuse"}
        ctx.pending = decision
        return {**update, "route": "act"}

    def act(state: GraphState, refuse_all: bool = False) -> dict[str, Any]:
        assert ctx.pending is not None
        results: list[tuple[ToolRequest, ToolCallRecord]] = []
        used, duplicates, new_items = state["tool_calls"], state["duplicates"], 0
        for request in ctx.pending.tool_requests:
            if refuse_all or used >= limits.max_tool_calls:
                record = ctx.gateway.refuse(
                    request.tool,
                    request.args,
                    "budget_exhausted",
                    "tool-call budget exhausted or report requested; submit the report now",
                )
            else:
                ctx.emit("tool_call", {"tool": request.tool, "args": request.args})
                record = ctx.gateway.execute(request.tool, request.args)
                used += 1
                duplicates += int(record.status == "duplicate")
                new_items += len(record.new_evidence_ids)
            ctx.emit("tool_result", record.to_event())
            results.append((request, record))
        ctx.pending = None
        ctx.planner.observe(results)
        ctx.refresh_board()
        assert ctx.board is not None
        ctx.emit("board_updated", _board_payload(ctx.board))
        no_progress = 0 if new_items else state["no_progress"] + 1
        return {"tool_calls": used, "duplicates": duplicates, "no_progress": no_progress}

    def refuse(state: GraphState) -> dict[str, Any]:
        return act(state, refuse_all=True)

    def finalize(state: GraphState) -> dict[str, Any]:
        assert ctx.board is not None
        stop = StopReason(state["stop_reason"] or StopReason.PLANNER_FAILED.value)
        draft = ctx.draft
        if draft is None:
            draft = fallback_draft(ctx.gateway.brief, ctx.signals, ctx.board, f"stopped: {stop.value}")
        ctx.report = validate_report(draft, ctx.gateway.brief, ctx.gateway.evidence, ctx.signals, ctx.board, stop)
        return {"route": "done", "stop_reason": stop.value}

    def route_from(state: GraphState) -> Literal["plan", "act", "refuse", "finalize"]:
        route = state["route"]
        return route if route in ("plan", "act", "refuse", "finalize") else "finalize"  # type: ignore[return-value]

    graph = StateGraph(GraphState)
    graph.add_node("guard", guard)
    graph.add_node("plan", plan)
    graph.add_node("act", act)
    graph.add_node("refuse", refuse)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "guard")
    graph.add_conditional_edges("guard", route_from, {"plan": "plan", "finalize": "finalize"})
    graph.add_conditional_edges("plan", route_from, {"act": "act", "refuse": "refuse", "finalize": "finalize"})
    graph.add_edge("act", "guard")
    graph.add_edge("refuse", "guard")
    graph.add_edge("finalize", END)
    return graph.compile()


def run_investigation(ctx: RunContext) -> IncidentReport:
    """Execute the graph to completion and return the validated report (always returns a report)."""
    initial: GraphState = {
        "step": 0,
        "tool_calls": 0,
        "duplicates": 0,
        "no_progress": 0,
        "final_attempts": 0,
        "force_reason": "",
        "stop_reason": "",
        "route": "",
    }
    # Each loop costs at most 3 super-steps (guard, plan, act/refuse); allow the forced-report attempts on top.
    recursion_limit = 3 * (ctx.limits.max_tool_calls + MAX_FINAL_ATTEMPTS + 4) + 5
    ctx.emit(
        "run_started",
        {
            "case_id": ctx.gateway.case_id,
            "planner": ctx.planner.label,
            "limits": ctx.limits.__dict__,
            "recursion_limit": recursion_limit,
        },
    )
    try:
        build_graph(ctx).invoke(initial, {"recursion_limit": recursion_limit})
    except GraphRecursionError:
        assert ctx.board is not None
        ctx.emit("limit_reached", {"reason": "recursion_limit", "recursion_limit": recursion_limit})
        draft = fallback_draft(ctx.gateway.brief, ctx.signals, ctx.board, "graph recursion limit reached")
        ctx.report = validate_report(
            draft, ctx.gateway.brief, ctx.gateway.evidence, ctx.signals, ctx.board, StopReason.NO_PROGRESS
        )
    assert ctx.report is not None
    ctx.emit(
        "evidence",
        {
            "items": [
                {
                    "id": e.evidence_id,
                    "kind": e.kind.value,
                    "service": e.service,
                    "summary": e.summary,
                    "collected_by_call": e.collected_by_call,
                }
                for e in ctx.gateway.evidence.values()
            ]
        },
    )
    ctx.emit("report", ctx.report.model_dump(mode="json"))
    return ctx.report
