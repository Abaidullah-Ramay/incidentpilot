"""FastAPI application: case browsing, investigation runs and their event streams.

Security posture (local demo): binds to loopback by default, has no mutation of any external system, exposes no
ground-truth labels, validates every path/body parameter, and returns a uniform error body. There is no auth because
there is nothing privileged to protect beyond starting read-only simulations; see docs/DEPLOYMENT.md before exposing it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from incidentpilot.config import PROJECT_ROOT, ExecutionMode, Settings, get_settings
from incidentpilot.data.manifest import manifest_status
from incidentpilot.data.store import CaseRepository, DatasetMissingError
from incidentpilot.data.topology import EDGES, SERVICES
from incidentpilot.orchestration.planners.anthropic_live import LiveConfigError
from incidentpilot.services.investigations import CapacityError, CaseNotFoundError, InvestigationService, limits_for
from incidentpilot.services.run_store import RunStore

from .schemas import CASE_ID_PATTERN, RUN_ID_PATTERN, ErrorResponse, Meta, StartInvestigation

CaseId = Annotated[str, Path(pattern=CASE_ID_PATTERN)]
RunId = Annotated[str, Path(pattern=RUN_ID_PATTERN)]
REPORTS_DIR = PROJECT_ROOT / "reports"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def _error(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    body = ErrorResponse.model_validate({"error": {"code": code, "message": message, "details": details}})
    return JSONResponse(status_code=status, content=body.model_dump())


def create_app(settings: Settings | None = None, service: InvestigationService | None = None) -> FastAPI:
    settings = settings or get_settings()
    repo = CaseRepository(settings.dataset_path)
    runs = RunStore(settings.runs_path)
    svc = service or InvestigationService(settings, repo, runs)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        svc.runs.mark_interrupted()
        yield
        svc.shutdown()

    app = FastAPI(
        title="IncidentPilot API",
        version="0.1.0",
        lifespan=lifespan,
        description="Bounded incident-investigation agent over synthetic telemetry (fictional data).",
    )

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()[:10]]
        return _error(422, "invalid_request", "request failed validation", details)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "not_found" if exc.status_code == 404 else "http_error"
        return _error(exc.status_code, code, str(exc.detail))

    @app.exception_handler(DatasetMissingError)
    async def _missing(_: Request, exc: DatasetMissingError) -> JSONResponse:
        return _error(503, "dataset_missing", str(exc))

    # ------------------------------------------------------------------ probes and metadata
    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        """Liveness: the process is serving requests."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    def readyz() -> JSONResponse:
        """Readiness: dataset seeded and matching the committed manifest; live credentials present if live mode."""
        checks: dict[str, Any] = {"dataset": manifest_status(settings.dataset_path)}
        live = settings.mode is ExecutionMode.LIVE
        checks["live_credentials"] = settings.live_credentials_present if live else "not required (fixture mode)"
        ready = checks["dataset"]["ok"] and (settings.live_credentials_present or not live)
        return JSONResponse(status_code=200 if ready else 503, content={"ready": ready, "checks": checks})

    @app.get("/meta", response_model=Meta, tags=["ops"])
    def meta() -> Meta:
        live = settings.mode is ExecutionMode.LIVE
        dataset = repo.meta() if settings.dataset_path.exists() else {}
        return Meta(
            mode=settings.mode.value,
            mode_label=(
                f"LIVE — Anthropic {settings.anthropic_model}"
                if live
                else "FIXTURE — simulated heuristic planner, no LLM, no network"
            ),
            model=settings.anthropic_model if live else None,
            live_ready=settings.live_credentials_present,
            limits={
                **limits_for(settings, None).__dict__,
                "max_concurrent_investigations": settings.max_concurrent_investigations,
            },
            dataset=dataset,
        )

    # ------------------------------------------------------------------ cases (no ground truth is ever exposed)
    @app.get("/cases", tags=["cases"])
    def list_cases() -> list[dict[str, Any]]:
        return [c.model_dump(mode="json") for c in repo.list_cases()]

    @app.get("/cases/{case_id}", tags=["cases"])
    def get_case(case_id: CaseId) -> dict[str, Any]:
        brief = repo.get_brief(case_id, list(SERVICES))
        if brief is None:
            raise ApiError(404, "case_not_found", f"case {case_id} does not exist")
        return brief.model_dump(mode="json")

    @app.get("/cases/{case_id}/timeline", tags=["cases"])
    def timeline(case_id: CaseId) -> dict[str, Any]:
        """Dashboard context for the human reviewer: alerts, deploys and key series for the reported service."""
        case = repo.get_case(case_id)
        if case is None:
            raise ApiError(404, "case_not_found", f"case {case_id} does not exist")
        metrics = [m.name for m in SERVICES[case.primary_service].metrics][:4]
        series = {
            m: [
                {"ts": p.ts.isoformat(), "value": p.value}
                for p in repo.metric_points(case_id, case.primary_service, m, case.window_start, case.window_end)
            ]
            for m in metrics
        }
        deploys = repo.deployments(case_id, case.window_start, case.window_end, None)
        return {
            "case_id": case_id,
            "service": case.primary_service,
            "window": [case.window_start.isoformat(), case.window_end.isoformat()],
            "alerts": [a.model_dump(mode="json") for a in repo.alerts(case_id)],
            "deployments": [d.model_dump(mode="json") for d in deploys],
            "series": series,
        }

    @app.get("/service-map", tags=["cases"])
    def service_map() -> dict[str, Any]:
        return {
            "services": [
                {"name": s.name, "owner_team": s.owner_team, "description": s.description, "external": s.external}
                for s in SERVICES.values()
            ],
            "edges": [e.model_dump() for e in EDGES],
        }

    # ------------------------------------------------------------------ investigations
    @app.post("/investigations", status_code=202, tags=["investigations"])
    def start(
        body: StartInvestigation,
        idempotency_key: Annotated[str | None, Header(max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")] = None,
    ) -> JSONResponse:
        try:
            record, created = svc.start(body.case_id, body.planner, body.max_tool_calls, idempotency_key)
        except CaseNotFoundError:
            raise ApiError(404, "case_not_found", f"case {body.case_id} does not exist") from None
        except CapacityError as exc:
            raise ApiError(429, "capacity", str(exc)) from None
        except LiveConfigError as exc:
            raise ApiError(503, "live_not_configured", str(exc)) from None
        return JSONResponse(status_code=202 if created else 200, content=record)

    @app.get("/investigations", tags=["investigations"])
    def recent(limit: Annotated[int, Query(ge=1, le=200)] = 50) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in r.items() if k != "report"}
            | {
                "root_cause": (r.get("report") or {}).get("root_cause"),
                "confidence": (r.get("report") or {}).get("confidence"),
            }
            for r in runs.recent(limit)
        ]

    @app.get("/investigations/{run_id}", tags=["investigations"])
    def get_run(run_id: RunId) -> dict[str, Any]:
        record = runs.get(run_id)
        if record is None:
            raise ApiError(404, "run_not_found", f"investigation {run_id} does not exist")
        return record

    @app.get("/investigations/{run_id}/events", tags=["investigations"])
    def events(
        run_id: RunId, after: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=1000)] = 500
    ) -> dict[str, Any]:
        record = runs.get(run_id)
        if record is None:
            raise ApiError(404, "run_not_found", f"investigation {run_id} does not exist")
        items = runs.events(run_id, after, limit)
        return {
            "run_id": run_id,
            "status": record["status"],
            "events": items,
            "next_after": items[-1]["seq"] if items else after,
        }

    # ------------------------------------------------------------------ evaluation artifacts
    @app.get("/evaluations", tags=["evaluation"])
    def evaluations() -> list[dict[str, Any]]:
        """Committed evaluation summaries under reports/ (fixed directory; no user-supplied paths)."""
        out = []
        for path in sorted(REPORTS_DIR.glob("*/metrics.json")):
            try:
                out.append({"run": path.parent.name, **json.loads(path.read_text())})
            except (OSError, json.JSONDecodeError):
                continue
        return out

    return app
