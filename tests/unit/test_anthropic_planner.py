"""Live planner against a fake Anthropic client: request shape, tool loop mapping, repairs, errors and usage.

No network: the client is injected. These tests pin the provider-facing contract (append-only history, untrusted
tool-output wrapping, bounded repairs, typed error handling) without spending money.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from incidentpilot.config import Settings
from incidentpilot.domain.models import CaseBrief, RootCause, StopReason
from incidentpilot.domain.signals import assess
from incidentpilot.orchestration.planner import PlannerView, ToolRequest
from incidentpilot.orchestration.planners.anthropic_live import (
    FALLBACK_BETA,
    MAX_REPAIR_CALLS,
    MAX_TOOL_RESULT_CHARS,
    AnthropicPlanner,
    LiveConfigError,
)
from incidentpilot.tools.gateway import ToolCallRecord

REQ = httpx2.Request("POST", "https://api.anthropic.invalid/v1/messages")


def usage(inp: int = 1000, out: int = 200, cread: int = 0, cwrite: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=inp, output_tokens=out, cache_read_input_tokens=cread, cache_creation_input_tokens=cwrite
    )


def tool_use(name: str, args: dict[str, Any], uid: str) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, input=args, id=uid)


def text(t: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=t)


def response(*blocks: Any, stop: str = "tool_use", model: str = "claude-opus-5-5", **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(
        content=list(blocks), stop_reason=stop, model=model, usage=usage(), _request_id="req_1", **extra
    )


def record(tool: str, status: str, result: dict[str, Any], **kw: Any) -> ToolCallRecord:
    return ToolCallRecord(
        index=1,
        tool=tool,
        raw_args={},
        purpose="p",
        hypothesis="triage",
        status=status,  # type: ignore[arg-type]
        result=result,
        **kw,
    )


GOOD_REPORT = {"root_cause": "unknown", "root_cause_summary": "Evidence does not separate the causes."}


class FakeClient:
    """Mimics ``client.beta.messages.create``; returns queued responses or raises queued exceptions."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kwargs: Any) -> Any:
        # Snapshot the messages list: the planner appends to it after the call returns.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def live_settings(make_settings: Callable[..., Settings]) -> Settings:
    return make_settings(mode="live")


@pytest.fixture
def view(brief_for: Callable[[str], CaseBrief]) -> PlannerView:
    return PlannerView(
        brief=brief_for("INC-2401"), evidence={}, signals=[], board=assess([]), calls=[], tool_calls_remaining=12
    )


def planner(settings: Settings, client: FakeClient, remaining: float = 120.0) -> AnthropicPlanner:
    return AnthropicPlanner(settings, client=client, deadline_remaining=lambda: remaining)


def test_missing_key_is_a_config_error(live_settings: Settings) -> None:
    with pytest.raises(LiveConfigError, match="ANTHROPIC_API_KEY"):
        AnthropicPlanner(live_settings)


def test_request_shape(live_settings: Settings, view: PlannerView) -> None:
    client = FakeClient(response(tool_use("submit_report", GOOD_REPORT, "tu_1")))
    planner(live_settings, client, remaining=30).decide(view)
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"] == {"effort": "medium"}
    assert call["cache_control"] == {"type": "ephemeral"}
    assert call["timeout"] == 30  # bounded by the remaining run deadline, not only the configured timeout
    assert call["betas"] == [FALLBACK_BETA] and call["fallbacks"] == "default"
    assert "thinking" not in call and "temperature" not in call
    assert "<case_brief>" in call["messages"][0]["content"]
    assert "split" not in call["messages"][0]["content"]  # dataset split is not shown to the model
    names = [t["name"] for t in call["tools"]]
    assert names[-1] == "submit_report" and "query_logs" in names
    assert "$ref" not in str(call["tools"][-1]["input_schema"])


def test_fallback_can_be_disabled(make_settings: Callable[..., Settings], view: PlannerView) -> None:
    client = FakeClient(response(tool_use("submit_report", GOOD_REPORT, "tu_1")))
    planner(make_settings(mode="live", anthropic_refusal_fallback=False), client).decide(view)
    assert "betas" not in client.calls[0] and "fallbacks" not in client.calls[0]


def test_tool_use_round_trip_is_append_only(live_settings: Settings, view: PlannerView) -> None:
    first = response(
        text("Checking the pool."),
        tool_use("query_metrics", {"service": "checkout-api"}, "tu_a"),
        tool_use("list_deployments", {}, "tu_b"),
    )
    client = FakeClient(first, response(tool_use("submit_report", GOOD_REPORT, "tu_c")))
    p = planner(live_settings, client)

    decision = p.decide(view)
    assert decision.kind == "tools"
    assert [(r.tool, r.call_id) for r in decision.tool_requests] == [
        ("query_metrics", "tu_a"),
        ("list_deployments", "tu_b"),
    ]
    assert decision.note == "Checking the pool."

    ok = record("query_metrics", "ok", {"points": [1]}, evidence_ids=["met:x"])
    bad = record("list_deployments", "rejected", {"error": "bad"}, error_code="validation_error")
    p.observe([(decision.tool_requests[0], ok), (decision.tool_requests[1], bad)])
    final = p.decide(PlannerView(**{**view.__dict__, "tool_calls_remaining": 10}))
    assert final.kind == "report" and final.draft is not None and final.draft.root_cause is RootCause.UNKNOWN

    second = client.calls[1]["messages"]
    assert second[1] == {"role": "assistant", "content": first.content}  # passed back unchanged
    results = second[2]["content"]
    assert [b["tool_use_id"] for b in results[:2]] == ["tu_a", "tu_b"]
    assert results[0]["content"].startswith('<tool_output untrusted="true">')
    assert results[1]["is_error"] is True and results[0]["is_error"] is False
    assert results[2] == {"type": "text", "text": "Budget: 10 tool call(s) remaining."}


def test_oversized_tool_output_is_truncated(live_settings: Settings, view: PlannerView) -> None:
    client = FakeClient(
        response(tool_use("query_logs", {}, "tu_a")), response(tool_use("submit_report", GOOD_REPORT, "tu_b"))
    )
    p = planner(live_settings, client)
    req = p.decide(view).tool_requests[0]
    huge = record("query_logs", "ok", {"lines": ["x" * 100] * 500})
    p.observe([(req, huge)])
    p.decide(view)
    block = client.calls[1]["messages"][2]["content"][0]["content"]
    assert len(block) < MAX_TOOL_RESULT_CHARS + 200
    assert "truncated" in block


def test_forced_report_instruction(live_settings: Settings, view: PlannerView) -> None:
    client = FakeClient(
        response(tool_use("query_logs", {}, "tu_a")), response(tool_use("submit_report", GOOD_REPORT, "tu_b"))
    )
    p = planner(live_settings, client)
    p.decide(view)
    p.decide(PlannerView(**{**view.__dict__, "force_report": True, "force_reason": "budget_exhausted"}))
    status = client.calls[1]["messages"][2]["content"][-1]["text"]
    assert "budget_exhausted" in status and "submit_report now" in status


def test_invalid_report_is_repaired_then_accepted(live_settings: Settings, view: PlannerView) -> None:
    bad = response(tool_use("query_logs", {}, "tu_x"), tool_use("submit_report", {"root_cause": "aliens"}, "tu_1"))
    client = FakeClient(bad, response(tool_use("submit_report", GOOD_REPORT, "tu_2")))
    decision = planner(live_settings, client).decide(view)
    assert decision.kind == "report"
    repair = client.calls[1]["messages"][-1]["content"]
    assert repair[0]["tool_use_id"] == "tu_x" and "Not executed" in repair[0]["content"]
    assert repair[1]["tool_use_id"] == "tu_1" and repair[1]["is_error"] is True
    assert "root_cause" in repair[1]["content"]


def test_repeatedly_invalid_report_gives_up(live_settings: Settings, view: PlannerView) -> None:
    bad = [response(tool_use("submit_report", {"root_cause": "aliens"}, f"tu_{i}")) for i in range(5)]
    client = FakeClient(*bad)
    decision = planner(live_settings, client).decide(view)
    assert decision.kind == "give_up" and decision.stop_reason is StopReason.PLANNER_FAILED
    assert len(client.calls) == MAX_REPAIR_CALLS + 1


def test_text_only_answers_are_nudged_then_fail(live_settings: Settings, view: PlannerView) -> None:
    client = FakeClient(*[response(text("It is the database."), stop="end_turn") for _ in range(5)])
    decision = planner(live_settings, client).decide(view)
    assert decision.kind == "give_up" and decision.stop_reason is StopReason.PLANNER_FAILED
    assert len(client.calls) == MAX_REPAIR_CALLS + 1
    assert "Plain-text answers are not accepted" in client.calls[1]["messages"][-1]["content"]


def test_refusal(live_settings: Settings, view: PlannerView) -> None:
    client = FakeClient(response(stop="refusal", stop_details=SimpleNamespace(category="cyber")))
    decision = planner(live_settings, client).decide(view)
    assert decision.stop_reason is StopReason.PROVIDER_REFUSAL and "cyber" in decision.note


def test_max_tokens(live_settings: Settings, view: PlannerView) -> None:
    decision = planner(live_settings, FakeClient(response(stop="max_tokens"))).decide(view)
    assert decision.stop_reason is StopReason.PLANNER_FAILED


@pytest.mark.parametrize(
    ("error", "stop", "fragment"),
    [
        (anthropic.APITimeoutError(request=REQ), StopReason.DEADLINE, "timed out"),
        (anthropic.APIConnectionError(request=REQ), StopReason.PLANNER_FAILED, "could not reach"),
        (
            anthropic.AuthenticationError("bad key", response=httpx2.Response(401, request=REQ), body=None),
            StopReason.PLANNER_FAILED,
            "401",
        ),
        (
            anthropic.RateLimitError("slow down", response=httpx2.Response(429, request=REQ), body=None),
            StopReason.PLANNER_FAILED,
            "429",
        ),
        (
            anthropic.BadRequestError("bad field", response=httpx2.Response(400, request=REQ), body=None),
            StopReason.PLANNER_FAILED,
            "400",
        ),
        (
            anthropic.InternalServerError("boom", response=httpx2.Response(529, request=REQ), body=None),
            StopReason.PLANNER_FAILED,
            "529",
        ),
    ],
)
def test_provider_errors_become_bounded_give_up(
    live_settings: Settings, view: PlannerView, error: Exception, stop: StopReason, fragment: str
) -> None:
    decision = planner(live_settings, FakeClient(error)).decide(view)
    assert decision.kind == "give_up" and decision.stop_reason is stop and fragment in decision.note


def test_no_call_when_deadline_has_passed(live_settings: Settings, view: PlannerView) -> None:
    client = FakeClient()
    decision = planner(live_settings, client, remaining=0.5).decide(view)
    assert decision.stop_reason is StopReason.DEADLINE and client.calls == []


def test_usage_and_cost_accumulate(live_settings: Settings, view: PlannerView) -> None:
    r1 = response(tool_use("query_logs", {}, "tu_a"))
    r1.usage = usage(inp=1_000_000, out=0)
    r2 = response(tool_use("submit_report", GOOD_REPORT, "tu_b"))
    r2.usage = usage(inp=0, out=100_000, cread=1_000_000)
    p = planner(live_settings, FakeClient(r1, r2))
    p.decide(view)
    p.decide(view)
    u = p.usage()
    assert (u.provider_calls, u.input_tokens, u.output_tokens, u.cache_read_tokens) == (
        2,
        1_000_000,
        100_000,
        1_000_000,
    )
    assert u.cost_usd == pytest.approx(4.0 + 2.0 + 0.20)
    assert p.served_models == {"claude-opus-5-5"} and p.request_ids == ["req_1", "req_1"]


def test_unpriced_served_model_makes_cost_unknown(live_settings: Settings, view: PlannerView) -> None:
    p = planner(live_settings, FakeClient(response(tool_use("submit_report", GOOD_REPORT, "tu"), model="mystery")))
    p.decide(view)
    assert p.usage().cost_usd is None


def test_tool_request_dataclass_keeps_call_id() -> None:
    assert ToolRequest("query_logs", {}, call_id="tu_1").call_id == "tu_1"
