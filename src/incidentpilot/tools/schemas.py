"""Typed, validated arguments for the five read-only investigation tools.

These models are the server-side contract. Any planner (fixture or LLM) must produce arguments that validate here;
``extra="forbid"`` means an attempt to smuggle e.g. ``case_id`` or ``command`` is rejected, not ignored.
Time bounds are checked against the *bound case* in the gateway, because only it knows the case window.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

LogLevel = Literal["INFO", "WARN", "ERROR"]
HypothesisTag = Literal[
    "triage", "db_pool_exhaustion", "slow_upstream", "config_regression", "queue_backlog", "false_alarm"
]

_SERVICE = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9-]*$", description="Service name from the case.")


class ToolArgs(BaseModel):
    """Fields every tool call carries so the decision is explicit and reviewable (not hidden reasoning)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    purpose: str = Field(min_length=3, max_length=240, description="One sentence: what this call checks and why.")
    hypothesis: HypothesisTag = Field(description="Hypothesis this call tests, or 'triage' for scoping.")


class TimeWindow(ToolArgs):
    start: datetime | None = Field(default=None, description="ISO-8601 UTC; defaults to the case window start.")
    end: datetime | None = Field(default=None, description="ISO-8601 UTC; defaults to the case window end.")


def _default_levels() -> list[LogLevel]:
    return ["ERROR", "WARN"]


class QueryLogsArgs(TimeWindow):
    service: str = _SERVICE
    levels: list[LogLevel] = Field(default_factory=_default_levels, max_length=3, description="Log levels to include.")
    contains: str | None = Field(default=None, min_length=2, max_length=80, description="Case-insensitive substring.")
    limit: int = Field(default=25, ge=1, le=50)


class QueryMetricsArgs(TimeWindow):
    service: str = _SERVICE
    metric: str = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")


class ListDeploymentsArgs(TimeWindow):
    service: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9-]*$")


class GetServiceDependenciesArgs(ToolArgs):
    service: str = _SERVICE


class ReadRunbookArgs(ToolArgs):
    runbook_id: str = Field(min_length=4, max_length=64, pattern=r"^rb:[a-z0-9-]+$")


TOOL_ARG_MODELS: dict[str, type[ToolArgs]] = {
    "query_logs": QueryLogsArgs,
    "query_metrics": QueryMetricsArgs,
    "list_deployments": ListDeploymentsArgs,
    "get_service_dependencies": GetServiceDependenciesArgs,
    "read_runbook": ReadRunbookArgs,
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    "query_logs": (
        "Search one service's logs inside the incident window. Returns match counts, messages grouped by pattern, "
        "and individual lines with citable log IDs. Read-only."
    ),
    "query_metrics": (
        "Summarise one metric series for one service: baseline, extreme value, ratio, capacity utilisation, first "
        "change time and missing data. Returns a citable series ID. Read-only. An unknown metric name returns the "
        "list of available metrics for that service."
    ),
    "list_deployments": (
        "List deployments and config changes in the window, optionally for one service, with timing relative to the "
        "symptom alert (earliest alert on the reported service). Read-only."
    ),
    "get_service_dependencies": (
        "Return the services this service calls (downstream dependencies) and the services that call it, with "
        "citable edge IDs. Read-only."
    ),
    "read_runbook": "Read one runbook from the catalog given in the case brief. Read-only.",
}


def anthropic_tool_definitions() -> list[dict[str, Any]]:
    """JSON-schema tool definitions for the Messages API, generated from the Pydantic models (single source)."""
    tools: list[dict[str, Any]] = []
    for name, model in TOOL_ARG_MODELS.items():
        schema = model.model_json_schema()
        schema.pop("title", None)
        for prop in schema.get("properties", {}).values():
            prop.pop("title", None)
        tools.append({"name": name, "description": TOOL_DESCRIPTIONS[name], "input_schema": schema})
    return tools
