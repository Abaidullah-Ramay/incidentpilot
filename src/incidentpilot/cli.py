"""Command-line entry point: ``uv run incidentpilot <command>``."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path

from incidentpilot.config import PROJECT_ROOT, ExecutionMode, get_settings
from incidentpilot.data.generator import DEFAULT_SEED, generate
from incidentpilot.data.manifest import committed_manifest, write_manifest
from incidentpilot.data.store import CaseRepository, write_dataset


def cmd_seed(args: argparse.Namespace) -> int:
    settings = get_settings()
    ds = generate(args.seed)
    content_hash = write_dataset(ds, settings.dataset_path, args.seed)
    print(
        f"seeded {len(ds.cases)} cases, {len(ds.logs)} log lines, {len(ds.metric_points)} metric points "
        f"→ {settings.dataset_path}"
    )
    print(f"content sha256: {content_hash}")
    if args.update_manifest:
        write_manifest(ds, args.seed)
        print("manifest and labels updated in data/fixtures/")
        return 0
    manifest = committed_manifest()
    if manifest is None:
        print("no committed manifest; run with --update-manifest to create one", file=sys.stderr)
        return 1
    if manifest["content_sha256"] != content_hash:
        print(
            f"MISMATCH with committed manifest ({manifest['content_sha256'][:16]}…). The generator or seed changed; "
            "review and run `incidentpilot seed --update-manifest` if intended.",
            file=sys.stderr,
        )
        return 1
    print("matches committed manifest ✓")
    return 0


def cmd_cases(_: argparse.Namespace) -> int:
    repo = CaseRepository(get_settings().dataset_path)
    for c in repo.list_cases():
        print(f"{c.case_id}  [{c.split.value:7}] {c.severity.value}  {c.primary_service:14} {c.title}")
    return 0


def cmd_investigate(args: argparse.Namespace) -> int:
    from incidentpilot.services.investigations import InvestigationService
    from incidentpilot.services.run_store import RunStore

    settings = get_settings()
    if settings.mode is ExecutionMode.LIVE and args.planner == "agent" and not args.allow_live:
        print("live mode calls the Anthropic API and costs money; add --allow-live to confirm", file=sys.stderr)
        return 2
    service = InvestigationService(settings, CaseRepository(settings.dataset_path), RunStore(settings.runs_path))
    try:
        outcome = service.run_sync(args.case_id, args.planner, args.max_tool_calls)
    finally:
        service.shutdown()
    events = service.runs.events(outcome.run_id, 0, 1000)
    if not args.json:
        print(f"run {outcome.run_id} — planner: {outcome.planner_label}")
        for e in events:
            if e["type"] == "tool_result":
                p = e["payload"]
                print(f"  #{p['index']:<2} {p['tool']:<25} {p['status']:<9} {p['purpose'][:70]}")
            elif e["type"] == "limit_reached":
                print(f"  ! limit: {e['payload']['reason']}")
        r = outcome.report
        print(f"\nroot cause: {r.root_cause.value} ({r.root_cause_service or '-'}) — confidence {r.confidence.value}")
        print(
            f"stop: {r.stop_reason.value}; tool calls: {outcome.tool_calls}; {outcome.elapsed_s:.2f}s; "
            f"usage: {outcome.usage}"
        )
        print(f"summary: {r.root_cause_summary}")
        print(f"citations: {', '.join(r.evidence_ids)}")
        for f in r.guardrail_flags:
            print(f"guardrail: {f.code} — {f.message}")
    else:
        print(
            json.dumps(
                {
                    "run_id": outcome.run_id,
                    "report": outcome.report.model_dump(mode="json"),
                    "usage": outcome.usage,
                    "tool_calls": outcome.tool_calls,
                },
                indent=2,
            )
        )
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    from incidentpilot.evaluation.runner import EvalConfigError, EvalRequest, run_evaluation
    from incidentpilot.services.investigations import PlannerKind

    planners: tuple[PlannerKind, ...] = ("baseline", "agent") if args.planner == "both" else (args.planner,)
    req = EvalRequest(
        split=args.split,
        planners=planners,
        out_dir=Path(args.out),
        limit=args.limit,
        case_ids=tuple(args.case or ()),
        allow_live=args.allow_live,
        max_total_cost_usd=args.max_cost,
    )
    try:
        result = run_evaluation(get_settings(), req)
    except EvalConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(result["execution"])
    for name, agg in result["planners"].items():
        if agg.get("n"):
            print(
                f"{name:9} accuracy {agg['accuracy']['correct']}/{agg['accuracy']['n']}  evidence recall "
                f"{agg['evidence_recall_mean']:.2f}  tool calls {agg['tool_calls']['mean']}  budget compliance "
                f"{agg['budget_compliance']['count']}/{agg['budget_compliance']['n']}  failures {len(agg['failures'])}"
            )
        else:
            print(f"{name:9} no completed runs; failures: {agg.get('failures')}")
    print(f"artifacts → {req.out_dir}")
    return 0


def cmd_api(_: argparse.Namespace) -> int:
    import uvicorn

    from incidentpilot.api.app import create_app

    settings = get_settings()
    uvicorn.run(create_app(settings), host=settings.api_host, port=settings.api_port, log_level="info")
    return 0


def cmd_ui(_: argparse.Namespace) -> int:
    settings = get_settings()
    app = PROJECT_ROOT / "ui" / "app.py"
    # Fixed argv (this interpreter + a file inside the project); no user input reaches the command.
    return subprocess.call(  # noqa: S603
        [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            str(app),
            "--server.address",
            settings.ui_host,
            "--server.port",
            str(settings.ui_port),
            "--client.toolbarMode",
            "minimal",
            "--browser.gatherUsageStats",
            "false",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(prog="incidentpilot", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("seed", help="generate the synthetic dataset into .runtime/ and verify the manifest")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--update-manifest", action="store_true", help="rewrite data/fixtures manifest + labels")
    p.set_defaults(func=cmd_seed)

    sub.add_parser("cases", help="list seeded incident cases").set_defaults(func=cmd_cases)

    p = sub.add_parser("investigate", help="run one investigation synchronously")
    p.add_argument("case_id")
    p.add_argument("--planner", choices=["agent", "baseline"], default="agent")
    p.add_argument("--max-tool-calls", type=int)
    p.add_argument("--allow-live", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_investigate)

    p = sub.add_parser("eval", help="evaluate planners against ground truth")
    p.add_argument("--split", choices=["dev", "holdout", "all"], default="holdout")
    p.add_argument("--planner", choices=["agent", "baseline", "both"], default="both")
    p.add_argument("--out", default=str(PROJECT_ROOT / ".runtime" / "eval"))
    p.add_argument("--limit", type=int)
    p.add_argument("--case", action="append", help="restrict to specific case IDs (repeatable)")
    p.add_argument("--allow-live", action="store_true")
    p.add_argument("--max-cost", type=float, default=5.0, help="cumulative estimated USD cap for live runs")
    p.set_defaults(func=cmd_eval)

    sub.add_parser("api", help="serve the HTTP API").set_defaults(func=cmd_api)
    sub.add_parser("ui", help="launch the Streamlit UI").set_defaults(func=cmd_ui)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
