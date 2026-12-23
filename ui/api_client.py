"""Thin HTTP client for the IncidentPilot API (the UI never imports backend services directly)."""

from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_BASE_URL = os.environ.get("INCIDENTPILOT_API_BASE_URL", "http://127.0.0.1:8105")


class ApiError(Exception):
    """Raised with a user-presentable message for any failed API call."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


class ApiClient:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            with httpx.Client(base_url=self.base_url, timeout=self._timeout) as client:
                response = client.request(method, path, **kwargs)
        except httpx.ConnectError:
            raise ApiError(
                f"Cannot reach the API at {self.base_url}. Start it with `uv run incidentpilot api`."
            ) from None
        except httpx.TimeoutException:
            raise ApiError(f"The API at {self.base_url} did not respond within {self._timeout:.0f}s.") from None
        if response.status_code >= 400:
            try:
                err = response.json().get("error", {})
            except ValueError:
                err = {}
            raise ApiError(err.get("message") or f"HTTP {response.status_code}", response.status_code, err.get("code"))
        return response.json()

    def readiness(self) -> dict[str, Any]:
        try:
            with httpx.Client(base_url=self.base_url, timeout=self._timeout) as client:
                return dict(client.get("/readyz").json())
        except (httpx.HTTPError, ValueError):
            raise ApiError(
                f"Cannot reach the API at {self.base_url}. Start it with `uv run incidentpilot api`."
            ) from None

    def meta(self) -> dict[str, Any]:
        return dict(self._request("GET", "/meta"))

    def cases(self) -> list[dict[str, Any]]:
        return list(self._request("GET", "/cases"))

    def case(self, case_id: str) -> dict[str, Any]:
        return dict(self._request("GET", f"/cases/{case_id}"))

    def timeline(self, case_id: str) -> dict[str, Any]:
        return dict(self._request("GET", f"/cases/{case_id}/timeline"))

    def service_map(self) -> dict[str, Any]:
        return dict(self._request("GET", "/service-map"))

    def start(self, case_id: str, planner: str, max_tool_calls: int | None) -> dict[str, Any]:
        return dict(
            self._request(
                "POST",
                "/investigations",
                json={"case_id": case_id, "planner": planner, "max_tool_calls": max_tool_calls},
            )
        )

    def runs(self, limit: int = 30) -> list[dict[str, Any]]:
        return list(self._request("GET", "/investigations", params={"limit": limit}))

    def run(self, run_id: str) -> dict[str, Any]:
        return dict(self._request("GET", f"/investigations/{run_id}"))

    def events(self, run_id: str, after: int = 0) -> dict[str, Any]:
        return dict(self._request("GET", f"/investigations/{run_id}/events", params={"after": after, "limit": 1000}))

    def evaluations(self) -> list[dict[str, Any]]:
        return list(self._request("GET", "/evaluations"))
