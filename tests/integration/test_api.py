"""HTTP contract via FastAPI's TestClient: readiness, error envelope, validation, async runs, idempotency, capacity."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from incidentpilot.api.app import create_app
from incidentpilot.config import Settings
from incidentpilot.data.store import CaseRepository, load_labels
from incidentpilot.services.investigations import InvestigationService
from incidentpilot.services.run_store import RunStore


@pytest.fixture
def client_for(make_settings: Callable[..., Settings]) -> Iterator[Callable[..., TestClient]]:
    opened: list[TestClient] = []

    def factory(**overrides: Any) -> TestClient:
        c = TestClient(create_app(make_settings(**overrides)))
        c.__enter__()  # run lifespan
        opened.append(c)
        return c

    yield factory
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture
def client(client_for: Callable[..., TestClient]) -> TestClient:
    return client_for()


def wait_done(client: TestClient, run_id: str, timeout: float = 20) -> dict[str, Any]:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        body: dict[str, Any] = client.get(f"/investigations/{run_id}").json()
        if body["status"] in {"completed", "failed"}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish")


def test_health_and_readiness(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["ready"] is True
    meta = client.get("/meta").json()
    assert meta["mode"] == "fixture" and "no LLM" in meta["mode_label"]
    assert meta["dataset"]["seed"] == "20260302"


def test_live_mode_without_key_is_not_ready(client_for: Callable[..., TestClient]) -> None:
    c = client_for(mode="live")
    assert c.get("/readyz").status_code == 503
    r = c.post("/investigations", json={"case_id": "INC-2401"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "live_not_configured"
    # the scripted baseline needs no provider, so it still runs
    assert c.post("/investigations", json={"case_id": "INC-2401", "planner": "baseline"}).status_code == 202


def test_cases_never_expose_labels(client: TestClient, make_settings: Callable[..., Settings]) -> None:
    labels = load_labels(make_settings().dataset_path)
    cases = client.get("/cases").json()
    assert len(cases) == 18
    for case in cases[:6]:
        body = client.get(f"/cases/{case['case_id']}").text + client.get(f"/cases/{case['case_id']}/timeline").text
        label = labels[case["case_id"]]
        assert label.rationale not in body
        assert "mandatory_evidence" not in body and "decoy_evidence" not in body


def test_error_envelope_and_validation(client: TestClient) -> None:
    missing = client.get("/cases/INC-9999")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "case_not_found"
    assert client.get("/no/such/route").json()["error"]["code"] == "not_found"
    bad_id = client.get("/cases/DROP TABLE")
    assert bad_id.status_code == 422 and bad_id.json()["error"]["code"] == "invalid_request"
    for body in (
        {"case_id": "INC-2401", "max_tool_calls": 0},
        {"case_id": "INC-2401", "max_tool_calls": 999},
        {"case_id": "INC-2401", "planner": "shell"},
        {"case_id": "INC-2401", "extra": "x"},
        {"case_id": "../etc"},
    ):
        r = client.post("/investigations", json=body)
        assert r.status_code == 422, body
    assert client.get("/investigations/not-a-run-id").status_code == 422
    assert client.get("/investigations/inv_0000000000000000").status_code == 404
    bad_key = client.post("/investigations", json={"case_id": "INC-2401"}, headers={"Idempotency-Key": "a b"})
    assert bad_key.status_code == 422


def test_run_lifecycle_and_events(client: TestClient) -> None:
    r = client.post("/investigations", json={"case_id": "INC-2401", "max_tool_calls": 10})
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    done = wait_done(client, run_id)
    assert done["status"] == "completed"
    assert done["report"]["root_cause"] == "db_pool_exhaustion"
    assert done["stats"]["tool_calls"] <= 10
    assert done["limits"]["max_tool_calls"] == 10

    first = client.get(f"/investigations/{run_id}/events", params={"limit": 3}).json()
    assert [e["seq"] for e in first["events"]] == [1, 2, 3]
    rest = client.get(f"/investigations/{run_id}/events", params={"after": first["next_after"]}).json()
    types = [e["type"] for e in first["events"] + rest["events"]]
    assert types[0] == "run_started" and types[-1] == "report" and "tool_call" in types

    listed = client.get("/investigations").json()
    assert listed[0]["run_id"] == run_id and listed[0]["root_cause"] == "db_pool_exhaustion"
    assert "report" not in listed[0]


def test_idempotent_start(client: TestClient) -> None:
    headers = {"Idempotency-Key": "demo-key-1"}
    a = client.post("/investigations", json={"case_id": "INC-2411"}, headers=headers)
    b = client.post("/investigations", json={"case_id": "INC-2411"}, headers=headers)
    assert (a.status_code, b.status_code) == (202, 200)
    assert a.json()["run_id"] == b.json()["run_id"]
    wait_done(client, a.json()["run_id"])
    assert len(client.get("/investigations").json()) == 1


def test_capacity_limit_returns_429(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(max_concurrent_investigations=1)
    svc = InvestigationService(settings, CaseRepository(settings.dataset_path), RunStore(settings.runs_path))
    with TestClient(create_app(settings, service=svc)) as c:
        assert svc._slots.acquire(blocking=False)  # occupy the only worker slot
        try:
            r = c.post("/investigations", json={"case_id": "INC-2401"})
            assert r.status_code == 429 and r.json()["error"]["code"] == "capacity"
        finally:
            svc._slots.release()
        assert c.post("/investigations", json={"case_id": "INC-2401"}).status_code == 202


def test_evaluations_endpoint_reads_committed_reports(client: TestClient) -> None:
    runs = {e["run"]: e for e in client.get("/evaluations").json()}
    assert {"fixture-dev", "fixture-holdout"} <= set(runs)
    assert runs["fixture-dev"]["execution"].startswith("FIXTURE")
