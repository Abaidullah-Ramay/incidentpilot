"""Evaluation runner on a small slice: artifacts, denominators, live-mode guard."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from incidentpilot.config import Settings
from incidentpilot.evaluation.runner import EvalConfigError, EvalRequest, run_evaluation


def test_fixture_evaluation_writes_artifacts(make_settings: Callable[..., Settings], tmp_path: Path) -> None:
    out = tmp_path / "eval"
    result = run_evaluation(make_settings(), EvalRequest("dev", ("baseline", "agent"), out, limit=4))
    assert result["execution"].startswith("FIXTURE")
    assert result["dataset"]["cases"] == ["INC-2401", "INC-2402", "INC-2403", "INC-2404"]
    agent = result["planners"]["agent"]
    assert agent["n"] == 4 and agent["accuracy"]["n"] == 4
    assert agent["budget_compliance"] == {"count": 4, "n": 4}
    assert agent["citations_valid_rate"] == 1.0
    assert agent["cost_usd_total"] == 0.0 and agent["tokens_total"] == 0
    assert result["planners"]["baseline"]["label"].startswith("fixed scripted baseline")

    metrics = json.loads((out / "metrics.json").read_text())
    assert metrics["dataset"]["content_sha256"] == result["dataset"]["content_sha256"]
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
    assert len(rows) == 8 and {r["planner"] for r in rows} == {"baseline", "agent"}
    report = (out / "report.md").read_text()
    assert "FIXTURE" in report and "INC-2401" in report


def test_live_evaluation_requires_explicit_opt_in(make_settings: Callable[..., Settings], tmp_path: Path) -> None:
    with pytest.raises(EvalConfigError, match="allow-live"):
        run_evaluation(make_settings(mode="live"), EvalRequest("dev", ("agent",), tmp_path))


def test_baseline_only_eval_in_live_mode_needs_no_opt_in(
    make_settings: Callable[..., Settings], tmp_path: Path
) -> None:
    result = run_evaluation(make_settings(mode="live"), EvalRequest("holdout", ("baseline",), tmp_path, limit=1))
    assert result["planners"]["baseline"]["n"] == 1
