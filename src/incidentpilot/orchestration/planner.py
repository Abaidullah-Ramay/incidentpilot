"""Planner contract shared by the fixture heuristic, the scripted baseline and the Anthropic (live) planner.

A planner only *proposes*: tool requests or a report draft. The graph decides whether a proposal runs (budget,
deadline, duplicates) and the gateway decides whether it is allowed (allowlist, validation, case scope).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from incidentpilot.domain.models import CaseBrief, Evidence, ReportDraft, Signal, StopReason
from incidentpilot.domain.signals import BoardAssessment
from incidentpilot.tools.gateway import ToolCallRecord


@dataclass(frozen=True)
class ToolRequest:
    tool: str
    args: dict[str, Any]
    call_id: str = ""


@dataclass
class PlannerDecision:
    kind: Literal["tools", "report", "give_up"]
    tool_requests: list[ToolRequest] = field(default_factory=list)
    draft: ReportDraft | None = None
    #: Short, externally meaningful summary of the decision (shown in the UI). Not chain-of-thought.
    note: str = ""
    stop_reason: StopReason | None = None


@dataclass(frozen=True)
class PlannerView:
    """Read-only snapshot the graph hands to the planner each step."""

    brief: CaseBrief
    evidence: dict[str, Evidence]
    signals: list[Signal]
    board: BoardAssessment
    calls: list[ToolCallRecord]
    tool_calls_remaining: int
    force_report: bool = False
    force_reason: str = ""


@dataclass
class UsageStats:
    provider_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    #: ``None`` means unknown (unpriced model), which is reported as unavailable rather than zero.
    cost_usd: float | None = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider_calls": self.provider_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cost_usd": round(self.cost_usd, 6) if self.cost_usd is not None else None,
        }


class Planner(Protocol):
    #: "fixture" | "baseline" | "live"
    kind: str
    #: Human-readable identity, recorded with every run (e.g. "anthropic:claude-opus-5-5").
    label: str

    def decide(self, view: PlannerView) -> PlannerDecision: ...

    def observe(self, results: list[tuple[ToolRequest, ToolCallRecord]]) -> None: ...

    def usage(self) -> UsageStats: ...
