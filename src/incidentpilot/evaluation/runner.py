"""Evaluation runner: baseline vs agent on a split, writing machine-readable and readable artifacts.

Outputs (in ``--out``): ``metrics.json`` (aggregate per planner, config, dataset hash), ``results.jsonl``
(per-example scores) and ``report.md`` (tables with denominators). Live mode needs both ``INCIDENTPILOT_MODE=live``
and the explicit ``allow_live`` flag, and stops once the cumulative estimated cost reaches ``max_total_cost_usd``.
"""

from __future__ import annotations

import json
import platform
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from incidentpilot.config import ExecutionMode, Settings
from incidentpilot.data.manifest import manifest_status
from incidentpilot.data.store import CaseRepository, load_labels
from incidentpilot.evaluation.scoring import ExampleScore, aggregate, score_example
from incidentpilot.services.investigations import InvestigationService, PlannerKind, limits_for
from incidentpilot.services.run_store import RunStore


class EvalConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class EvalRequest:
    split: str  # dev | holdout | all
    planners: tuple[PlannerKind, ...]
    out_dir: Path
    limit: int | None = None
    case_ids: tuple[str, ...] = ()
    allow_live: bool = False
    max_total_cost_usd: float = 5.0


def run_evaluation(settings: Settings, req: EvalRequest, live_client: Any | None = None) -> dict[str, Any]:
    live = settings.mode is ExecutionMode.LIVE and "agent" in req.planners
    if live and not req.allow_live:
        raise EvalConfigError("live evaluation spends real money; pass --allow-live to confirm")
    status = manifest_status(settings.dataset_path)
    if not status["ok"]:
        raise EvalConfigError(f"dataset not ready: {status['message']}")

    repo = CaseRepository(settings.dataset_path)
    labels = load_labels(settings.dataset_path)
    runs = RunStore(settings.runtime_dir / "eval_runs.sqlite")
    service = InvestigationService(settings, repo, runs, live_client=live_client)
    cases = [c for c in repo.list_cases() if req.split == "all" or c.split.value == req.split]
    if req.case_ids:
        cases = [c for c in cases if c.case_id in req.case_ids]
    if req.limit is not None:
        cases = cases[: req.limit]
    limits = limits_for(settings, None)

    scores: dict[str, list[ExampleScore]] = {p: [] for p in req.planners}
    failures: dict[str, list[dict[str, Any]]] = {p: [] for p in req.planners}
    labels_by_planner: dict[str, str] = {}
    spent = 0.0
    stopped_early = None
    try:
        for planner in req.planners:
            for case in cases:
                if spent >= req.max_total_cost_usd:
                    stopped_early = f"cumulative estimated cost reached ${spent:.4f}"
                    break
                try:
                    outcome = service.run_sync(case.case_id, planner)
                except Exception as exc:  # record and continue: one failure must not hide the rest of the split
                    failures[planner].append({"case_id": case.case_id, "error": f"{type(exc).__name__}: {exc}"[:300]})
                    continue
                labels_by_planner[planner] = outcome.planner_label
                events = runs.events(outcome.run_id, 0, 1000)
                collected = {item["id"] for e in events if e["type"] == "evidence" for item in e["payload"]["items"]}
                path = [e["payload"]["tool"] for e in events if e["type"] == "tool_result"]
                cost = outcome.usage.get("cost_usd")
                spent += float(cost or 0.0)
                scores[planner].append(
                    score_example(
                        report=outcome.report,
                        label=labels[case.case_id],
                        split=case.split.value,
                        planner=planner,
                        collected=collected,
                        tool_calls=outcome.tool_calls,
                        max_tool_calls=limits.max_tool_calls,
                        latency_s=outcome.elapsed_s,
                        deadline_s=limits.deadline_seconds,
                        usage=outcome.usage,
                        tool_path=path,
                    )
                )
    finally:
        service.shutdown()

    meta = repo.meta()
    result = {
        "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "execution": ("LIVE provider: Anthropic " + settings.anthropic_model)
        if live
        else "FIXTURE: deterministic heuristic planner (no LLM). Measures pipeline + heuristic, not LLM quality.",
        "dataset": {
            "version": meta.get("version"),
            "seed": meta.get("seed"),
            "content_sha256": meta.get("content_hash"),
            "split": req.split,
            "cases": [c.case_id for c in cases],
        },
        "config": {
            **limits.__dict__,
            "mode": settings.mode.value,
            "model": settings.anthropic_model if live else None,
            "effort": settings.anthropic_effort if live else None,
            "python": platform.python_version(),
        },
        "planners": {p: {"label": labels_by_planner.get(p), **aggregate(scores[p], failures[p])} for p in req.planners},
        "stopped_early": stopped_early,
    }
    _write(req.out_dir, result, [s for p in req.planners for s in scores[p]])
    return result


def _write(out: Path, result: dict[str, Any], rows: list[ExampleScore]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "metrics.json").write_text(json.dumps(result, indent=2) + "\n")
    with (out / "results.jsonl").open("w") as fh:
        for row in rows:
            fh.write(json.dumps(row.as_dict()) + "\n")
    (out / "report.md").write_text(render_markdown(result, rows))


def _frac(d: dict[str, Any], key: str = "count") -> str:
    return f"{d[key]}/{d['n']}" if d.get("n") else "n/a"


def render_markdown(result: dict[str, Any], rows: list[ExampleScore]) -> str:
    planners = result["planners"]
    lines = [
        f"# Evaluation — split `{result['dataset']['split']}`",
        "",
        f"- **Execution:** {result['execution']}",
        f"- **Timestamp:** {result['timestamp']}",
        f"- **Dataset:** v{result['dataset']['version']}, seed {result['dataset']['seed']}, sha256 "
        f"`{str(result['dataset']['content_sha256'])[:16]}…`, {len(result['dataset']['cases'])} cases",
        f"- **Limits:** {result['config']['max_tool_calls']} tool calls, "
        f"{result['config']['deadline_seconds']}s deadline",
        "",
        "| Metric | " + " | ".join(planners) + " |",
        "|---|" + "---|" * len(planners),
    ]

    def row(name: str, fn: Any) -> str:
        cells = []
        for agg in planners.values():
            try:
                cells.append(fn(agg) if agg.get("n") else "n/a")
            except (KeyError, TypeError):
                cells.append("n/a")
        return f"| {name} | " + " | ".join(cells) + " |"

    lines += [
        row(
            "Root cause correct (incl. unknown)",
            lambda a: f"{a['accuracy']['correct']}/{a['accuracy']['n']} ({a['accuracy']['value']:.0%})",
        ),
        row("Planner proposal correct (pre-guardrail)", lambda a: f"{a['planner_accuracy_before_guardrails']:.0%}"),
        row("Abstained when truth is unknown", lambda a: _frac(a["unknown_handling"]["abstained_when_truth_unknown"])),
        row("Mandatory evidence recall (cited)", lambda a: f"{a['evidence_recall_mean']:.2f}"),
        row("Mandatory evidence recall (collected)", lambda a: f"{a['looked_recall_mean']:.2f}"),
        row("Citations valid", lambda a: f"{a['citations_valid_rate']:.0%}"),
        row("Decoy cited", lambda a: _frac(a["decoy_cited"])),
        row("Remediation appropriate", lambda a: _frac(a["remediation_appropriate"])),
        row("Tool calls mean / max", lambda a: f"{a['tool_calls']['mean']} / {a['tool_calls']['max']}"),
        row("Budget/deadline compliance", lambda a: _frac(a["budget_compliance"])),
        row("Distinct tool paths", lambda a: str(a["distinct_tool_paths"])),
        row("Latency mean (s)", lambda a: f"{a['latency_s']['mean']}"),
        row(
            "Estimated cost (USD)",
            lambda a: "unavailable" if a["cost_usd_total"] is None else f"{a['cost_usd_total']:.4f}",
        ),
        row("Failed runs", lambda a: str(len(a["failures"]))),
        "",
        "## Per-example results",
        "",
        "| Case | Split | Planner | Truth | Predicted | Conf. | Stop | Calls | Ev. recall | Decoy | Flags |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        mark = "✅" if r.correct else "❌"
        lines.append(
            f"| {r.case_id} | {r.split} | {r.planner} | {r.truth} | {mark} {r.predicted} | {r.confidence} | "
            f"{r.stop_reason} | {r.tool_calls} | {r.evidence_recall:.2f} | {'yes' if r.decoy_cited else 'no'} | "
            f"{', '.join(r.guardrail_flags) or '—'} |"
        )
    if result.get("stopped_early"):
        lines += ["", f"**Stopped early:** {result['stopped_early']}"]
    return "\n".join(lines) + "\n"
