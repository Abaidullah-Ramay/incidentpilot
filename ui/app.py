"""IncidentPilot — Streamlit work surface for on-call engineers and reviewers.

Run with ``uv run incidentpilot ui`` (API must be running: ``uv run incidentpilot api``).
All data shown is fictional and synthetic. The execution mode (fixture vs live) is always visible.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
from api_client import ApiClient, ApiError

CAUSE_LABELS = {
    "db_pool_exhaustion": "DB connection-pool exhaustion",
    "slow_upstream": "Slow upstream dependency",
    "config_regression": "Configuration regression",
    "queue_backlog": "Queue backlog / consumer lag",
    "false_alarm": "False alarm (no user impact)",
    "unknown": "Unknown — evidence insufficient",
}
STATUS_MARK = {
    "supported": "▲ supported",
    "refuted": "▼ refuted",
    "inconclusive": "◆ inconclusive",
    "untested": "○ untested",
}
CONFIDENCE_COLOR = {"high": "green", "medium": "orange", "low": "red"}
# Telemetry is UTC; render axes in UTC so they match the case window (browsers default to local time).
UTC_X = alt.X("ts:T", title=None, scale=alt.Scale(type="utc"), axis=alt.Axis(format="%H:%M"))
DEMO_CASES = {"INC-2401": "Demo · 5xx after rollout", "INC-2411": "Contrast · ambiguous"}

st.set_page_config(page_title="IncidentPilot", page_icon="🛰️", layout="wide")
st.markdown(
    """
    <style>
      .block-container {padding-top: 1.6rem; max-width: 1400px;}
      div[data-testid="stMetricValue"] {font-size: 1.35rem;}
      .ip-muted {color: #5f6b7a; font-size: 0.88rem;}
      .ip-mono {font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem;}
    </style>
    """,
    unsafe_allow_html=True,
)

api = ApiClient()


# ------------------------------------------------------------------ data access (cached where static)
@st.cache_data(ttl=30, show_spinner=False)
def load_meta() -> dict[str, Any]:
    return api.meta()


@st.cache_data(ttl=300, show_spinner=False)
def load_cases() -> list[dict[str, Any]]:
    return api.cases()


@st.cache_data(ttl=300, show_spinner=False)
def load_case(case_id: str) -> dict[str, Any]:
    return api.case(case_id)


@st.cache_data(ttl=300, show_spinner=False)
def load_timeline(case_id: str) -> dict[str, Any]:
    return api.timeline(case_id)


@st.cache_data(ttl=3600, show_spinner=False)
def load_service_map() -> dict[str, Any]:
    return api.service_map()


def fetch_run(run_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    return api.run(run_id), api.events(run_id)["events"]


# ------------------------------------------------------------------ header and availability
try:
    readiness = api.readiness()
    meta = load_meta()
except ApiError as exc:
    st.title("🛰️ IncidentPilot")
    st.error(exc.message)
    st.code(
        "uv run incidentpilot seed\n"
        "uv run incidentpilot api     # terminal 1\n"
        "uv run incidentpilot ui      # terminal 2",
        language="bash",
    )
    st.stop()

head_l, head_r = st.columns([3, 2], vertical_alignment="bottom")
with head_l:
    st.title("🛰️ IncidentPilot")
    st.caption(
        "Bounded, tool-using incident investigation over **fictional** telemetry. Read-only tools; every "
        "recommendation requires human approval."
    )
with head_r:
    live = meta["mode"] == "live"
    st.badge(
        meta["mode_label"], icon=":material/bolt:" if live else ":material/science:", color="violet" if live else "gray"
    )
    ds = meta.get("dataset", {})
    st.markdown(
        f"<span class='ip-muted'>Dataset v{ds.get('version', '?')} · seed {ds.get('seed', '?')} · sha256 "
        f"<span class='ip-mono'>{str(ds.get('content_hash', '?'))[:12]}…</span></span>",
        unsafe_allow_html=True,
    )

if not readiness.get("ready"):
    checks = readiness.get("checks", {})
    st.warning(f"API is not ready: {json.dumps(checks)}. Run `uv run incidentpilot seed` and restart the API.")

cases = load_cases()
if not cases:
    st.info("No incidents found. Seed the dataset with `uv run incidentpilot seed`.")
    st.stop()
case_ids = [c["case_id"] for c in cases]
by_id = {c["case_id"]: c for c in cases}
st.session_state.setdefault("case_id", "INC-2401" if "INC-2401" in by_id else case_ids[0])
st.session_state.setdefault("run_id", None)

# ------------------------------------------------------------------ sidebar: queue and controls
with st.sidebar:
    st.subheader("Incident queue")
    for cid, label in DEMO_CASES.items():
        if cid in by_id and st.button(label, use_container_width=True, key=f"quick-{cid}"):
            st.session_state.case_id = cid
            st.session_state.run_id = None
    case_id = st.selectbox(
        "Incident",
        case_ids,
        index=case_ids.index(st.session_state.case_id),
        format_func=lambda cid: f"{cid} · {by_id[cid]['severity'].upper()} · {by_id[cid]['title']}",
    )
    if case_id != st.session_state.case_id:
        st.session_state.case_id = case_id
        st.session_state.run_id = None
    case = by_id[case_id]
    st.caption(f"Split: `{case['split']}` · reported service: `{case['primary_service']}`")

    st.divider()
    st.subheader("Investigate")
    planner_choice = st.segmented_control(
        "Investigator",
        ["Agent", "Scripted baseline"],
        default="Agent",
        help="The baseline always runs the same three queries, then keyword rules.",
    )
    max_budget = int(meta["limits"]["max_tool_calls"])
    budget = st.slider(
        "Tool-call budget",
        1,
        max_budget,
        max_budget,
        help="Server maximum applies; the agent must stop within this many calls.",
    )
    if st.button("Start investigation", type="primary", use_container_width=True):
        try:
            record = api.start(case_id, "baseline" if planner_choice == "Scripted baseline" else "agent", budget)
            st.session_state.run_id = record["run_id"]
            st.session_state["_last_status"] = "queued"  # lets the progress panel refresh the page on completion
            st.success(f"Started {record['run_id']} — see the Investigation tab.")
        except ApiError as exc:
            st.error(exc.message)

    st.divider()
    st.subheader("Recent runs")
    try:
        history = [r for r in api.runs(40) if r["case_id"] == case_id]
    except ApiError as exc:
        history = []
        st.caption(exc.message)
    if not history:
        st.caption("No runs for this incident yet.")
    for r in history[:8]:
        cause = CAUSE_LABELS.get(r.get("root_cause") or "", r["status"])
        label = f"{r['planner_kind']} · {cause}"
        if st.button(
            label, key=f"run-{r['run_id']}", use_container_width=True, help=f"{r['run_id']} · {r['created_at']}"
        ):
            st.session_state.run_id = r["run_id"]


# ------------------------------------------------------------------ helpers
def render_incident(case_id: str) -> None:
    brief = load_case(case_id)
    tl = load_timeline(case_id)
    st.markdown(f"#### {brief['title']}")
    st.markdown(f"**Reported:** {brief['reported_symptom']}")
    c1, c2, c3 = st.columns(3)
    c1.metric("Severity", brief["severity"].upper())
    c2.metric("Reported service", brief["primary_service"])
    c3.metric("Window (UTC)", f"{brief['window_start'][11:16]}–{brief['window_end'][11:16]}")

    st.markdown("##### Reported-service telemetry")
    series = {metric: points for metric, points in tl["series"].items() if points}
    if series:
        marks = [
            {"ts": d["deployed_at"], "kind": "deploy", "event": f"deploy {d['service']} {d['version']}"}
            for d in tl["deployments"]
        ]
        marks += [{"ts": a["fired_at"], "kind": "alert", "event": f"alert {a['name']}"} for a in tl["alerts"]]
        mdf = pd.DataFrame(marks, columns=["ts", "kind", "event"])
        mdf["ts"] = pd.to_datetime(mdf["ts"])
        mdf["utc"] = mdf["ts"].dt.strftime("%H:%M UTC")
        st.caption("Dashed lines: :red[deploys] and :blue[alerts]. Hover a line or point for details.")
        for metric, points in series.items():
            df = pd.DataFrame(points)
            df["ts"] = pd.to_datetime(df["ts"])
            df["utc"] = df["ts"].dt.strftime("%H:%M UTC")
            line = (
                alt.Chart(df)
                .mark_line(strokeWidth=1.6, color="#3b5bdb")
                .encode(
                    x=UTC_X,
                    y=alt.Y("value:Q", title=None, axis=alt.Axis(minExtent=48, tickCount=3)),
                    tooltip=[alt.Tooltip("utc:N", title="time"), alt.Tooltip("value:Q", format=".4g")],
                )
            )
            rules = (
                alt.Chart(mdf)
                .mark_rule(strokeDash=[4, 3])
                .encode(
                    x=UTC_X,
                    color=alt.Color(
                        "kind:N",
                        scale=alt.Scale(domain=["deploy", "alert"], range=["#e03131", "#1c7ed6"]),
                        legend=None,
                    ),
                    tooltip=["event:N", alt.Tooltip("utc:N", title="time")],
                )
            )
            title = alt.TitleParams(metric, anchor="start", fontSize=12, fontWeight="normal", color="#495057")
            st.altair_chart(alt.layer(line, rules).properties(height=150, title=title), use_container_width=True)
    else:
        st.info("No first-party telemetry for this service.")
    left, right = st.columns([2, 3])
    with left:
        st.markdown("##### Alerts")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "fired (UTC)": a["fired_at"][11:16],
                        "alert": a["name"],
                        "service": a["service"],
                        "severity": a["severity"],
                    }
                    for a in brief["alerts"]
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    with right:
        st.markdown("##### Service map")
        smap = load_service_map()
        dot = [
            "digraph G {",
            "rankdir=LR; bgcolor=transparent;",
            'node [shape=box, style="rounded,filled", fillcolor="#f4f6f8", color="#9aa5b1", fontname="Helvetica", '
            "fontsize=10];",
            'edge [color="#9aa5b1", arrowsize=0.6];',
        ]
        for s in smap["services"]:
            style = 'fillcolor="#ffe3e3", color="#c92a2a", penwidth=2' if s["name"] == brief["primary_service"] else ""
            if s["external"]:
                style = 'style="rounded,dashed", fillcolor="white"'
            dot.append(f'"{s["name"]}" [{style}];')
        dot += [f'"{e["source"]}" -> "{e["target"]}";' for e in smap["edges"]]
        dot.append("}")
        st.graphviz_chart("\n".join(dot), use_container_width=True)
        st.caption("Red: reported service · dashed: external dependency (no first-party telemetry)")


def _arg_summary(args: dict[str, Any]) -> str:
    return " ".join(f"{v}" for k, v in args.items() if k in ("service", "metric", "runbook_id", "contains"))


def render_step(p: dict[str, Any]) -> None:
    status = p["status"]
    icon = {"ok": "✅", "duplicate": "♻️", "rejected": "⛔", "error": "⚠️"}.get(status, "•")
    with st.expander(f"{icon} #{p['index']} `{p['tool']}` {_arg_summary(p['args'])} — {status}"):
        st.markdown(f"**Purpose:** {p['purpose'] or '—'}  \n**Tests hypothesis:** `{p['hypothesis']}`")
        if p.get("error_code"):
            st.error(f"`{p['error_code']}` — {p['result'].get('error') or p['result'].get('note')}")
        result = p.get("result", {})
        if p["tool"] == "query_metrics" and "summary" in result:
            st.write(result["summary"])
            pts = result.get("points") or []
            if pts:
                df = pd.DataFrame(pts, columns=["ts", "value"])
                df["ts"] = pd.to_datetime(df["ts"])
                st.altair_chart(
                    alt.Chart(df)
                    .mark_area(opacity=0.35, line=True)
                    .encode(x=UTC_X, y=alt.Y("value:Q", title=None))
                    .properties(height=110),
                    use_container_width=True,
                )
            if result.get("telemetry_gap"):
                st.warning(f"Telemetry gap: {result['telemetry_gap']}")
        elif p["tool"] == "query_logs" and "patterns" in result:
            st.caption(f"{result['total_matches']} matching lines · {result['returned']} returned")
            if result["patterns"]:
                st.dataframe(
                    pd.DataFrame(result["patterns"])[["count", "pattern", "first", "last"]],
                    hide_index=True,
                    use_container_width=True,
                )
        elif p["tool"] == "list_deployments":
            for d in result.get("deployments", []):
                st.markdown(f"- `{d['id']}` {d['summary']}")
        elif p["tool"] == "get_service_dependencies" and "calls" in result:
            st.markdown("**Calls:** " + (", ".join(f"`{c['service']}` ({c['kind']})" for c in result["calls"]) or "—"))
            st.markdown("**Called by:** " + (", ".join(f"`{c['service']}`" for c in result["called_by"]) or "—"))
        elif p["tool"] == "read_runbook" and "body" in result:
            st.markdown(f"**{result['title']}**")
            st.text(result["body"])
        with st.popover("Arguments & evidence IDs"):
            st.json(p["args"])
            st.write(p.get("evidence_ids", [])[:40])


def render_board(board: dict[str, Any] | None) -> None:
    if not board:
        st.caption("The evidence board fills in as tools return results.")
        return
    rows = [
        {
            "hypothesis": CAUSE_LABELS.get(h["hypothesis"], h["hypothesis"]),
            "score": h["score"],
            "status": STATUS_MARK.get(h["status"], h["status"]),
            "evidence": f"+{len(h['supporting'])} / −{len(h['refuting'])}",
        }
        for h in board["hypotheses"]
    ]
    df = pd.DataFrame(rows).sort_values("score", ascending=False)
    chart = (
        alt.Chart(df)
        .mark_bar()
        .encode(
            x=alt.X("score:Q", title="analyzer score"),
            y=alt.Y("hypothesis:N", sort="-x", title=None, axis=alt.Axis(labelLimit=260)),
            color=alt.condition("datum.score >= 0", alt.value("#3b5bdb"), alt.value("#c92a2a")),
            tooltip=["hypothesis", "score", "status", "evidence"],
        )
        .properties(height=170)
    )
    st.altair_chart(chart, use_container_width=True)
    st.dataframe(
        df.drop(columns=["score"]),
        hide_index=True,
        use_container_width=True,
        column_config={
            "hypothesis": st.column_config.TextColumn("Hypothesis", width="medium"),
            "status": st.column_config.TextColumn("Status", width="small"),
            "evidence": st.column_config.TextColumn("For / against", width="small"),
        },
    )
    verdict = "decisive" if board["decisive"] else "not decisive (needs score ≥ 4 and margin ≥ 2)"
    st.caption(
        f"Leader: **{board['leader'] or 'none'}** — {verdict}. Scores come from deterministic analyzers, "
        "not from the planner."
    )
    if board.get("gaps"):
        st.warning("Telemetry gaps: " + ", ".join(board["gaps"]))


def render_investigation(run_id: str) -> None:
    try:
        run, events = fetch_run(run_id)
    except ApiError as exc:
        st.error(exc.message)
        return
    status = run["status"]
    limits = run.get("limits") or {}
    stats = run.get("stats") or {}
    tool_events = [e["payload"] for e in events if e["type"] == "tool_result"]
    executed = sum(1 for p in tool_events if p.get("error_code") != "budget_exhausted")
    board = next((e["payload"] for e in reversed(events) if e["type"] == "board_updated"), None)

    m = st.columns(5)
    m[0].metric("Status", status)
    m[1].metric("Tool calls", f"{executed} / {limits.get('max_tool_calls', '?')}")
    m[2].metric("Evidence items", stats.get("evidence_items", "…"))
    m[3].metric("Elapsed", f"{stats['elapsed_s']:.2f}s" if "elapsed_s" in stats else "…")
    usage = run.get("usage") or {}
    m[4].metric(
        "Est. cost",
        "n/a (no LLM)"
        if run.get("mode") != "live"
        else (f"${usage['cost_usd']:.4f}" if usage.get("cost_usd") is not None else "…"),
    )
    st.progress(
        min(1.0, executed / max(1, int(limits.get("max_tool_calls", 1)))), text=f"Planner: {run.get('planner_label')}"
    )
    if status == "failed":
        st.error(f"Run failed: {run.get('error')}")
    for e in events:
        if e["type"] == "limit_reached":
            st.warning(f"Limit reached: **{e['payload']['reason']}** {e['payload'].get('detail', '')}")

    left, right = st.columns([3, 2])
    with left:
        st.markdown("##### Tool decisions")
        if not tool_events:
            st.caption("Waiting for the first tool call…" if status in ("queued", "running") else "No tool calls.")
        notes = [e["payload"]["note"] for e in events if e["type"] == "planner_decision"]
        for i, p in enumerate(tool_events):
            if i < len(notes) and notes[i]:
                st.markdown(f"<span class='ip-muted'>Decision: {notes[i]}</span>", unsafe_allow_html=True)
            render_step(p)
    with right:
        st.markdown("##### Evidence board")
        render_board(board)

    if status in ("completed", "failed") and st.session_state.get("_last_status") in ("queued", "running"):
        st.session_state["_last_status"] = status
        st.rerun(scope="app")  # refresh the report tab once the run finishes
    st.session_state["_last_status"] = status


def render_report(run_id: str) -> None:
    run, events = fetch_run(run_id)
    report = run.get("report")
    if not report:
        st.info(
            "The report appears here when the investigation finishes."
            if run["status"] != "failed"
            else f"Run failed: {run.get('error')}"
        )
        return
    evidence = {i["id"]: i for e in events if e["type"] == "evidence" for i in e["payload"]["items"]}
    st.markdown(f"### {CAUSE_LABELS.get(report['root_cause'], report['root_cause'])}")
    with st.container(horizontal=True, wrap=True, gap="small"):
        st.badge(f"confidence: {report['confidence']}", color=CONFIDENCE_COLOR.get(report["confidence"], "gray"))
        st.badge(f"stop: {report['stop_reason']}", color="gray")
        st.badge(f"service: {report.get('root_cause_service') or '—'}", color="blue")
    st.caption(f"Planner: {run.get('planner_label')} · mode: {run.get('mode')}")
    for flag in report["guardrail_flags"]:
        st.warning(f"Guardrail `{flag['code']}`: {flag['message']}")
    st.write(report["root_cause_summary"])
    st.caption(f"Why this confidence: {report['confidence_rationale']}")

    c1, c2 = st.columns([3, 2])
    with c1:
        st.markdown("##### Cited evidence")
        if report["evidence_ids"]:
            for i in report["evidence_ids"]:
                item = evidence.get(i, {})
                st.markdown(f"- `{i}` · *{item.get('kind', '?')}* — {item.get('summary', '')}")
        else:
            st.caption("No citations.")
        st.markdown("##### Hypotheses considered")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "hypothesis": CAUSE_LABELS.get(h["hypothesis"], h["hypothesis"]),
                        "status": STATUS_MARK.get(h["status"], h["status"]),
                        "note": h["note"],
                        "evidence": ", ".join(h["evidence_ids"][:3]),
                    }
                    for h in report["hypotheses"]
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    with c2:
        st.markdown("##### Proposed remediation")
        for r in report["remediation"]:
            with st.container(border=True):
                st.markdown(f"**{r['action_type'].replace('_', ' ').capitalize()}**")
                st.write(r["description"])
                if r.get("risk"):
                    st.caption(f"Risk: {r['risk']}")
                st.badge("Requires human approval · not executed", icon=":material/gavel:", color="orange")
        st.markdown("##### Handoff")
        st.write(f"Owner: **{report['handoff']['owner_team']}** (`{report['handoff']['service']}`)")
        for check in report["handoff"].get("next_checks", []):
            st.markdown(f"- {check}")
        st.markdown("##### Symptoms")
        for s in report["symptoms"]:
            st.markdown(f"- {s}")
        if report["limitations"]:
            st.markdown("##### Limitations")
            for lim in report["limitations"]:
                st.markdown(f"- {lim}")


def render_evaluations() -> None:
    try:
        evals = api.evaluations()
    except ApiError as exc:
        st.error(exc.message)
        return
    if not evals:
        st.info(
            "No committed evaluation artifacts found under reports/. Run `uv run incidentpilot eval --split holdout "
            "--out reports/fixture-holdout`."
        )
        return
    chosen = st.selectbox("Evaluation run", [e["run"] for e in evals])
    ev = next(e for e in evals if e["run"] == chosen)
    st.info(f"**{ev['execution']}**")
    st.caption(
        f"{ev['timestamp']} · split `{ev['dataset']['split']}` · {len(ev['dataset']['cases'])} cases · dataset "
        f"sha256 {str(ev['dataset']['content_sha256'])[:12]}…"
    )
    rows = []
    for name, a in ev["planners"].items():
        if not a.get("n"):
            continue
        rows.append(
            {
                "planner": name,
                "correct": f"{a['accuracy']['correct']}/{a['accuracy']['n']}",
                "abstained on unknown": f"{a['unknown_handling']['abstained_when_truth_unknown']['count']}/"
                f"{a['unknown_handling']['abstained_when_truth_unknown']['n']}",
                "evidence recall": a["evidence_recall_mean"],
                "decoys cited": f"{a['decoy_cited']['count']}/{a['decoy_cited']['n']}",
                "remediation ok": f"{a['remediation_appropriate']['count']}/{a['remediation_appropriate']['n']}",
                "mean tool calls": a["tool_calls"]["mean"],
                "budget compliance": f"{a['budget_compliance']['count']}/{a['budget_compliance']['n']}",
                "cost (USD)": (
                    "n/a (no LLM)"
                    if not a.get("tokens_total")
                    else "unavailable"
                    if a["cost_usd_total"] is None
                    else f"{a['cost_usd_total']:.4f}"
                ),
            }
        )
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    st.caption("Per-example tables and failure discussion: reports/<run>/report.md and docs/EVALUATION_REPORT.md.")


# ------------------------------------------------------------------ main tabs
tab_incident, tab_run, tab_report, tab_eval, tab_about = st.tabs(
    ["Incident", "Investigation", "Report", "Evaluation", "How it works"]
)

with tab_incident:
    try:
        render_incident(case_id)
    except ApiError as exc:
        st.error(exc.message)

run_id = st.session_state.run_id
with tab_run:
    if not run_id:
        st.info(
            "Choose an incident and press **Start investigation** in the sidebar. Every tool decision, its purpose, "
            "the validated arguments and the result will appear here."
        )
    else:
        try:
            running = api.run(run_id)["status"] in ("queued", "running")
        except ApiError as exc:
            st.error(exc.message)
            running = False
        st.fragment(run_every=1.0 if running else None)(render_investigation)(run_id)

with tab_report:
    if not run_id:
        st.info("No investigation selected yet.")
    else:
        try:
            render_report(run_id)
        except ApiError as exc:
            st.error(exc.message)

with tab_eval:
    render_evaluations()

with tab_about:
    st.markdown(
        """
**What happens when you press Start.** A LangGraph loop asks the planner for its next step. The planner can only
propose calls to five read-only tools (`query_logs`, `query_metrics`, `list_deployments`, `get_service_dependencies`,
`read_runbook`). The gateway validates arguments, scopes every query to this incident's window and services, and
records each result as citable evidence. Deterministic analyzers score competing hypotheses on an evidence board.

**Limits enforced in code, not in prompts.** Tool-call budget, wall-clock deadline, duplicate-call and no-progress
caps, per-run token/cost caps (live mode) and a recursion limit. When a soft limit is hit the planner gets at most two
chances to report with what it has; after that, guardrails assemble an *unknown* report.

**Report validation.** Citations not collected in this run are removed. A cause with no valid citation, or one the
evidence board refutes, becomes *unknown*. Confidence comes from the board (score, margin, evidence kinds, gaps),
never from the model. Remediation is a proposal only — nothing in this system can change anything.

**Fixture vs live.** Fixture mode uses a deterministic heuristic planner: no network, no LLM, labelled everywhere.
Live mode uses Claude via the Anthropic API with the same tools, limits and validation.
        """
    )
