"""Request/response contracts for the HTTP API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CASE_ID_PATTERN = r"^INC-\d{4}$"
RUN_ID_PATTERN = r"^inv_[0-9a-f]{16}$"


class StartInvestigation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=CASE_ID_PATTERN)
    planner: Literal["agent", "baseline"] = "agent"
    max_tool_calls: int | None = Field(
        default=None, ge=1, le=40, description="Optional lower budget; capped at the server maximum."
    )


class ErrorBody(BaseModel):
    code: str
    message: str
    details: Any | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


class Meta(BaseModel):
    mode: str
    mode_label: str
    model: str | None
    live_ready: bool
    limits: dict[str, Any]
    dataset: dict[str, str]
