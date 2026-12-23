"""Core domain types shared by the data store, tools, planners, validator, API and evaluation.

Evidence IDs are *stable source IDs* (``log:INC-2401:0042``, ``met:INC-2401:checkout-api:error_rate``,
``dep:INC-2401:1``, ``rb:db-pool-exhaustion``, ``edge:checkout-api>orders-db``). Ground-truth labels refer to the
same IDs, which is what makes citation support and evidence recall deterministically scoreable.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class RootCause(StrEnum):
    DB_POOL_EXHAUSTION = "db_pool_exhaustion"
    SLOW_UPSTREAM = "slow_upstream"
    CONFIG_REGRESSION = "config_regression"
    QUEUE_BACKLOG = "queue_backlog"
    FALSE_ALARM = "false_alarm"
    UNKNOWN = "unknown"


#: Hypotheses the agent can test; ``unknown`` is an outcome, not a hypothesis.
HYPOTHESES: tuple[RootCause, ...] = tuple(c for c in RootCause if c is not RootCause.UNKNOWN)


class RemediationType(StrEnum):
    ROLLBACK_DEPLOYMENT = "rollback_deployment"
    REVERT_CONFIG = "revert_config"
    ADJUST_CONNECTION_POOL = "adjust_connection_pool"
    ENABLE_CIRCUIT_BREAKER = "enable_circuit_breaker"
    SCALE_CONSUMERS = "scale_consumers"
    TUNE_ALERT = "tune_alert"
    GATHER_MORE_DATA = "gather_more_data"
    ESCALATE_TO_OWNER = "escalate_to_owner"


class Severity(StrEnum):
    SEV1 = "sev1"
    SEV2 = "sev2"
    SEV3 = "sev3"


class Split(StrEnum):
    DEV = "dev"
    HOLDOUT = "holdout"


# --------------------------------------------------------------------------- dataset entities


class Alert(BaseModel):
    alert_id: str
    name: str
    service: str
    metric: str
    fired_at: datetime
    severity: Severity
    description: str


class CaseSummary(BaseModel):
    """What an on-call engineer sees in the incident queue. Never contains ground truth."""

    case_id: str
    title: str
    severity: Severity
    primary_service: str
    reported_symptom: str
    window_start: datetime
    window_end: datetime
    split: Split


class CaseBrief(CaseSummary):
    """Case summary plus the material handed to an investigator at the start of a run."""

    alerts: list[Alert]
    services: list[str]
    runbook_catalog: list[dict[str, str]]


class LogRecord(BaseModel):
    log_id: str
    ts: datetime
    service: str
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"]
    message: str


class MetricPoint(BaseModel):
    ts: datetime
    value: float


class Deployment(BaseModel):
    deployment_id: str
    service: str
    version: str
    deployed_at: datetime
    summary: str
    config_changes: dict[str, str] = Field(default_factory=dict)


class DependencyEdge(BaseModel):
    edge_id: str
    source: str
    target: str
    kind: Literal["http", "sql", "cache", "queue_publish", "queue_consume", "external_http"]


class Runbook(BaseModel):
    runbook_id: str
    title: str
    applies_to: list[RootCause]
    body: str


class GroundTruth(BaseModel):
    """Evaluation label. Stored separately and never reachable from tools or API routes."""

    case_id: str
    root_cause: RootCause
    root_service: str | None
    #: Each inner list is an any-of group: citing one ID from the group satisfies it.
    mandatory_evidence: list[list[str]]
    decoy_evidence: list[str]
    acceptable_remediations: list[RemediationType]
    rationale: str


# --------------------------------------------------------------------------- run-time evidence


class EvidenceKind(StrEnum):
    LOG = "log"
    METRIC = "metric"
    DEPLOYMENT = "deployment"
    DEPENDENCY = "dependency"
    RUNBOOK = "runbook"
    NO_DATA = "no_data"


class Evidence(BaseModel):
    """One citable fact collected by a tool call in this run."""

    model_config = ConfigDict(frozen=True)

    evidence_id: str
    kind: EvidenceKind
    service: str | None
    summary: str
    collected_by_call: int
    attributes: dict[str, Any] = Field(default_factory=dict)


class Signal(BaseModel):
    """Deterministic analyzer finding that moves one hypothesis up (weight > 0) or down (weight < 0)."""

    model_config = ConfigDict(frozen=True)

    rule: str
    hypothesis: RootCause
    weight: int
    evidence_ids: tuple[str, ...]
    description: str


class HypothesisStatus(StrEnum):
    UNTESTED = "untested"
    SUPPORTED = "supported"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


class HypothesisState(BaseModel):
    hypothesis: RootCause
    score: int
    status: HypothesisStatus
    supporting: list[str]
    refuting: list[str]


# --------------------------------------------------------------------------- report


class RemediationProposal(BaseModel):
    action_type: RemediationType
    description: str = Field(max_length=600)
    evidence_ids: list[str] = Field(default_factory=list, max_length=12)
    risk: str = Field(default="", max_length=300)
    #: Invariant: every proposal needs human approval; v1 has no executor at all.
    requires_approval: Literal[True] = True


class HypothesisAssessment(BaseModel):
    hypothesis: RootCause
    status: HypothesisStatus
    note: str = Field(default="", max_length=400)
    evidence_ids: list[str] = Field(default_factory=list, max_length=12)


class ReportDraft(BaseModel):
    """What a planner proposes. Untrusted until the validator turns it into an ``IncidentReport``."""

    model_config = ConfigDict(extra="forbid")

    symptoms: list[str] = Field(default_factory=list, max_length=8)
    root_cause: RootCause
    root_cause_service: str | None = None
    root_cause_summary: str = Field(max_length=1200)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    hypotheses: list[HypothesisAssessment] = Field(default_factory=list, max_length=6)
    remediation: list[RemediationProposal] = Field(default_factory=list, max_length=5)
    limitations: list[str] = Field(default_factory=list, max_length=8)
    next_checks: list[str] = Field(default_factory=list, max_length=6)


class ConfidenceLevel(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class StopReason(StrEnum):
    SUBMITTED = "submitted"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE = "deadline"
    NO_PROGRESS = "no_progress"
    REPEATED_CALLS = "repeated_calls"
    COST_LIMIT = "cost_limit"
    PLANNER_FAILED = "planner_failed"
    PROVIDER_REFUSAL = "provider_refusal"


class GuardrailFlag(BaseModel):
    code: str
    message: str


class IncidentReport(BaseModel):
    """Validated, reviewer-facing report. Every cited ID was collected in this run for this case."""

    case_id: str
    symptoms: list[str]
    root_cause: RootCause
    root_cause_service: str | None
    root_cause_summary: str
    evidence_ids: list[str]
    hypotheses: list[HypothesisAssessment]
    confidence: ConfidenceLevel
    confidence_rationale: str
    remediation: list[RemediationProposal]
    limitations: list[str]
    handoff: dict[str, Any]
    stop_reason: StopReason
    guardrail_flags: list[GuardrailFlag]
    planner_root_cause: RootCause
