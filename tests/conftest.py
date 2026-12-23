"""Shared fixtures: a seeded dataset in a temporary runtime directory and helpers to build runs.

Tests never read ``.env`` or the developer's ``.runtime``; every Settings object is constructed explicitly.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from incidentpilot.config import ExecutionMode, Settings
from incidentpilot.data.generator import DEFAULT_SEED, GeneratedDataset, generate
from incidentpilot.data.store import CaseRepository, write_dataset
from incidentpilot.data.topology import SERVICES
from incidentpilot.domain.models import CaseBrief
from incidentpilot.orchestration.graph import RunContext, RunLimits
from incidentpilot.orchestration.planner import Planner
from incidentpilot.tools.gateway import ToolGateway


@pytest.fixture(scope="session")
def dataset() -> GeneratedDataset:
    return generate(DEFAULT_SEED)


@pytest.fixture(scope="session")
def runtime_dir(tmp_path_factory: pytest.TempPathFactory, dataset: GeneratedDataset) -> Path:
    root = tmp_path_factory.mktemp("runtime")
    write_dataset(dataset, root / "dataset.sqlite", DEFAULT_SEED)
    return root


@pytest.fixture
def make_settings(runtime_dir: Path, tmp_path: Path) -> Callable[..., Settings]:
    """Settings pointing at the shared seeded dataset but a per-test runs database."""

    def factory(**overrides: Any) -> Settings:
        run_dir = tmp_path / "rt"
        run_dir.mkdir(exist_ok=True)
        dataset_link = run_dir / "dataset.sqlite"
        if not dataset_link.exists():
            dataset_link.symlink_to(runtime_dir / "dataset.sqlite")
        values: dict[str, Any] = {"runtime_dir": run_dir, "mode": ExecutionMode.FIXTURE, "ANTHROPIC_API_KEY": None}
        values.update(overrides)
        return Settings(_env_file=None, **values)  # type: ignore[call-arg]

    return factory


@pytest.fixture(scope="session")
def repo(runtime_dir: Path) -> CaseRepository:
    return CaseRepository(runtime_dir / "dataset.sqlite")


@pytest.fixture
def brief_for(repo: CaseRepository) -> Callable[[str], CaseBrief]:
    def factory(case_id: str) -> CaseBrief:
        brief = repo.get_brief(case_id, list(SERVICES))
        assert brief is not None
        return brief

    return factory


@pytest.fixture
def gateway_for(repo: CaseRepository, brief_for: Callable[[str], CaseBrief]) -> Callable[[str], ToolGateway]:
    return lambda case_id: ToolGateway(repo, brief_for(case_id))


class EventLog:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events.append((event_type, payload))

    def of(self, event_type: str) -> list[dict[str, Any]]:
        return [p for t, p in self.events if t == event_type]


@pytest.fixture
def make_context(gateway_for: Callable[[str], ToolGateway]) -> Callable[..., tuple[RunContext, EventLog]]:
    def factory(case_id: str, planner: Planner, **limits: Any) -> tuple[RunContext, EventLog]:
        log = EventLog()
        values: dict[str, Any] = {"max_tool_calls": 12, "deadline_seconds": 60.0}
        values.update(limits)
        clock = values.pop("clock", None)
        ctx = RunContext(gateway_for(case_id), planner, RunLimits(**values), log, **({"clock": clock} if clock else {}))
        return ctx, log

    return factory
