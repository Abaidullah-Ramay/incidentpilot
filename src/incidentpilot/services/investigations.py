"""Investigation use cases: build a planner, run the graph, persist events and the validated report.

Used by the API (asynchronous, bounded worker pool) and by the CLI/evaluation (synchronous). Both paths go through
``execute`` so behaviour is identical.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal

from incidentpilot.config import ExecutionMode, Settings
from incidentpilot.data.store import CaseRepository
from incidentpilot.data.topology import SERVICES
from incidentpilot.domain.models import IncidentReport
from incidentpilot.observability.events import now_iso
from incidentpilot.orchestration.graph import RunContext, RunLimits, run_investigation
from incidentpilot.orchestration.planner import Planner
from incidentpilot.orchestration.planners.anthropic_live import AnthropicPlanner, LiveConfigError
from incidentpilot.orchestration.planners.baseline import BaselineInvestigator
from incidentpilot.orchestration.planners.fixture import FixturePlanner
from incidentpilot.services.run_store import RunStore
from incidentpilot.tools.gateway import ToolGateway

logger = logging.getLogger("incidentpilot")

PlannerKind = Literal["agent", "baseline"]


class CaseNotFoundError(LookupError):
    pass


class CapacityError(RuntimeError):
    """All worker slots are busy; the caller should retry later (HTTP 429)."""


@dataclass
class RunOutcome:
    run_id: str
    report: IncidentReport
    tool_calls: int
    elapsed_s: float
    usage: dict[str, Any]
    planner_label: str
    served_models: list[str]


def build_planner(
    kind: PlannerKind, settings: Settings, deadline_remaining: Callable[[], float], live_client: Any | None = None
) -> Planner:
    if kind == "baseline":
        return BaselineInvestigator()
    if settings.mode is ExecutionMode.LIVE:
        return AnthropicPlanner(settings, client=live_client, deadline_remaining=deadline_remaining)
    return FixturePlanner()


def limits_for(settings: Settings, max_tool_calls: int | None) -> RunLimits:
    """Clients may lower the budget, never raise it above the server maximum."""
    budget = settings.max_tool_calls if max_tool_calls is None else min(max_tool_calls, settings.max_tool_calls)
    live = settings.mode is ExecutionMode.LIVE
    return RunLimits(
        max_tool_calls=max(1, budget),
        deadline_seconds=settings.deadline_seconds,
        max_duplicate_calls=settings.max_duplicate_calls,
        max_no_progress_calls=settings.max_no_progress_calls,
        max_run_tokens=settings.max_run_tokens if live else None,
        max_run_cost_usd=settings.max_run_cost_usd if live else None,
    )


class InvestigationService:
    def __init__(
        self, settings: Settings, repo: CaseRepository, runs: RunStore, live_client: Any | None = None
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.runs = runs
        self._live_client = live_client
        self._pool = ThreadPoolExecutor(
            max_workers=settings.max_concurrent_investigations, thread_name_prefix="investigation"
        )
        self._slots = threading.BoundedSemaphore(settings.max_concurrent_investigations)
        self._start_lock = threading.Lock()

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ async (API)
    def start(
        self, case_id: str, kind: PlannerKind, max_tool_calls: int | None, idempotency_key: str | None = None
    ) -> tuple[dict[str, Any], bool]:
        """Queue a run. Returns (run record, created). Same idempotency key ⇒ same run, no second execution."""
        if self.repo.get_case(case_id) is None:
            raise CaseNotFoundError(case_id)
        if kind == "agent" and self.settings.mode is ExecutionMode.LIVE and not self.settings.live_credentials_present:
            raise LiveConfigError("live mode is enabled but ANTHROPIC_API_KEY is not set")
        with self._start_lock:  # check-then-insert on the idempotency key must be atomic within this process
            if idempotency_key:
                existing = self.runs.by_idempotency_key(idempotency_key)
                if existing is not None:
                    return existing, False
            if not self._slots.acquire(blocking=False):
                raise CapacityError(f"{self.settings.max_concurrent_investigations} investigations already running")
            run_id = f"inv_{uuid.uuid4().hex[:16]}"
            limits = limits_for(self.settings, max_tool_calls)
            label = "pending"
            self.runs.create(run_id, case_id, kind, label, self._mode_label(kind), limits.__dict__, idempotency_key)

        def job() -> None:
            try:
                self.execute(run_id, case_id, kind, limits)
            finally:
                self._slots.release()

        self._pool.submit(job)
        record = self.runs.get(run_id)
        assert record is not None
        return record, True

    # ------------------------------------------------------------------ sync (CLI, eval, worker)
    def run_sync(self, case_id: str, kind: PlannerKind, max_tool_calls: int | None = None) -> RunOutcome:
        if self.repo.get_case(case_id) is None:
            raise CaseNotFoundError(case_id)
        run_id = f"inv_{uuid.uuid4().hex[:16]}"
        limits = limits_for(self.settings, max_tool_calls)
        self.runs.create(run_id, case_id, kind, "pending", self._mode_label(kind), limits.__dict__, None)
        outcome = self.execute(run_id, case_id, kind, limits)
        if outcome is None:
            record = self.runs.get(run_id) or {}
            raise RuntimeError(f"investigation {run_id} failed: {record.get('error')}")
        return outcome

    def execute(self, run_id: str, case_id: str, kind: PlannerKind, limits: RunLimits) -> RunOutcome | None:
        seq = 0
        lock = threading.Lock()

        def emit(event_type: str, payload: dict[str, Any]) -> None:
            nonlocal seq
            with lock:
                seq += 1
                self.runs.append_event(run_id, seq, event_type, payload)

        started = time.monotonic()
        self.runs.update(run_id, status="running", started_at=now_iso())
        try:
            brief = self.repo.get_brief(case_id, list(SERVICES))
            assert brief is not None
            planner = build_planner(
                kind, self.settings, lambda: limits.deadline_seconds - (time.monotonic() - started), self._live_client
            )
            self.runs.update(run_id, planner_label=planner.label)
            ctx = RunContext(ToolGateway(self.repo, brief), planner, limits, emit)
            report = run_investigation(ctx)
        except Exception as exc:  # a run must never take the worker down; record and surface the failure
            logger.exception("investigation %s failed", run_id)
            emit("error", {"message": f"{type(exc).__name__}: {str(exc)[:300]}"})
            self.runs.update(run_id, status="failed", finished_at=now_iso(), error=f"{type(exc).__name__}: {exc}"[:500])
            return None
        elapsed = time.monotonic() - started
        usage = planner.usage().as_dict()
        served = sorted(getattr(planner, "served_models", set()))
        executed = sum(1 for c in ctx.gateway.calls if c.error_code != "budget_exhausted")
        stats = {
            "tool_calls": executed,
            "elapsed_s": round(elapsed, 3),
            "evidence_items": len(ctx.gateway.evidence),
            "served_models": served,
        }
        self.runs.update(
            run_id,
            status="completed",
            finished_at=now_iso(),
            report=report.model_dump(mode="json"),
            usage=usage,
            stats=stats,
        )
        return RunOutcome(run_id, report, executed, elapsed, usage, planner.label, served)

    def _mode_label(self, kind: PlannerKind) -> str:
        if kind == "baseline":
            return "baseline"
        return self.settings.mode.value
