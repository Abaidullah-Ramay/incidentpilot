"""Opt-in live smoke test against the real Anthropic API. Costs money; never runs in CI.

Run with:  INCIDENTPILOT_RUN_LIVE_TESTS=1 ANTHROPIC_API_KEY=... uv run pytest -m live
"""

from __future__ import annotations

import os
from collections.abc import Callable

import pytest

from incidentpilot.config import Settings
from incidentpilot.data.store import CaseRepository
from incidentpilot.services.investigations import InvestigationService
from incidentpilot.services.run_store import RunStore

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("INCIDENTPILOT_RUN_LIVE_TESTS") != "1" or not os.environ.get("ANTHROPIC_API_KEY"),
        reason="live test: set INCIDENTPILOT_RUN_LIVE_TESTS=1 and ANTHROPIC_API_KEY (spends real money)",
    ),
]


def test_live_demo_case(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(mode="live", ANTHROPIC_API_KEY=os.environ["ANTHROPIC_API_KEY"], max_run_cost_usd=0.75)
    svc = InvestigationService(settings, CaseRepository(settings.dataset_path), RunStore(settings.runs_path))
    try:
        out = svc.run_sync("INC-2401", "agent")
    finally:
        svc.shutdown()
    report = out.report
    # Structural guarantees hold whatever the model concludes; the diagnosis itself is not asserted.
    assert out.tool_calls <= settings.max_tool_calls
    assert all(r.requires_approval for r in report.remediation)
    assert out.usage["provider_calls"] >= 1 and out.usage["input_tokens"] > 0
    assert out.served_models
