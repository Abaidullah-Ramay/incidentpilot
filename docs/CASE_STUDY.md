# Case study: IncidentPilot

## Problem

During an incident, an on-call engineer has to correlate alerts, metrics, logs, deploys and dependencies under time pressure. The right path differs per incident:
- a pool-exhaustion outage after a rollout needs deploy timing plus pool metrics;
- a slow cache needs the dependency path and upstream latency;
- a false alarm needs proof that users were *not* affected.

A single fixed retrieval step can't cover these paths, and an unbounded agent is not safe to point at production.

IncidentPilot explores a bounded version of the problem: an agent with narrow, read-only tools over one incident's data, under hard budgets. Its job is to return a report that someone else can check: every claim cites collected evidence, confidence is derived from that evidence, and remediation is only proposed.

All data is fictional and generated. The results describe this system on synthetic incidents, not on any real operations team.

## Approach

**Build the evaluation surface first.** The generator renders 18 incidents from declarative specs. These cover six classes (pool exhaustion, slow upstream, config regression, queue backlog, false alarm, genuinely ambiguous) and include deliberate traps:
- decoy alerts that fire before the real symptom;
- innocent deploys;
- telemetry gaps;
- an injection string in a log line;
- one false alarm phrased in a way the rules don't know.

Labels name the *evidence* a good investigation must cite (as any-of groups) and the decoys it must not rely on, not only the answer. That made it possible to score investigations deterministically, without an LLM judge.

**Keep authority out of the model.** The planner, whether the heuristic or Claude, only *proposes* tool calls or a report. The rest is ordinary code:
- a LangGraph loop decides whether a call runs (budget, deadline, duplicates, progress, cost);
- a gateway decides whether it is allowed (allowlist, schema, case scope);
- a validator decides what reaches the final report (citation membership, refutation, computed confidence).

**One interface, three planners.** The fixture planner made the system runnable and testable with no key or network. The scripted baseline gives a fixed point to compare against. The Anthropic planner is the real integration. All three share every other component, so fixture runs exercise the real validation, limits, API and UI.

## Key decisions and why

| Decision | Alternative considered | Reason |
|---|---|---|
| Manual Messages API tool loop | SDK tool runner; Managed Agents | Each tool call needs an in-app authorise/refuse decision and must count against a budget. The tools read a local file, so a hosted sandbox adds nothing |
| Confidence from a deterministic evidence board | Model self-rating | The project rules forbid self-rated confidence. The board also makes "unknown" a computed outcome rather than a mood |
| Stable evidence IDs (`met:INC-2401:checkout-api:db_pool_in_use`) | Free-text citations | Labels and validation become set operations; fabricated or cross-case IDs are trivial to reject |
| Rejected and duplicate calls count against the budget | Count only successful calls | Otherwise a model could probe the gateway indefinitely |
| SQLite (read-only dataset, WAL run store) | Postgres, JSON files | Zero setup, transactional event log, read-only enforcement at the connection level |
| Streamlit over HTTP | Streamlit importing services directly | Keeps the API the one boundary, so the UI exercises the same contract as any client |

## What broke and what it taught

- **The demo first concluded the right cause for the wrong reason.** Deploy timing was measured from the *first* alert, which in INC-2401 is a decoy that fired 18 minutes before the real symptom. The real rollout therefore looked too old to matter. Anchoring "minutes before symptom" on the earliest alert on the *reported* service fixed it. Decoys need to be first-class in both data and logic.
- **The heuristic ran out of budget by following the dependency graph in declaration order** (INC-2403). Ranking leads by how often a service is named in error logs, then deploy targets, then callees, matches how a person triages.
- **A runner-up hypothesis was marked "tested" without being tested.** This was a small bookkeeping bug that showed up as a `NoneType` crash in one path. Unit tests on the board now cover it.
- **Charts lied about time.** Altair rendered timestamps in the browser's local zone while all data and reports are UTC. Every axis now uses a UTC scale, verified in screenshots.
- **The red-team test caught a gap in my own test.** A hostile report used a non-existent remediation type. The planner correctly entered a repair round, and the fake client had no response queued for it. The test now asserts exactly one repair round.

## Outcome (fixture mode only)

The deterministic heuristic agent, compared with the fixed three-call baseline:

| Split | Baseline correct | Agent correct | Agent evidence recall | Budget compliance |
|---|---|---|---|---|
| dev (12) | 7/12 | 12/12 | 0.75 | 12/12 |
| holdout (6) | 3/6 | 5/6 | 0.81 | 6/6 |

The single holdout miss (INC-2417, an edited alert threshold) ends as `unknown` at low confidence, not as a wrong cause. That is the failure mode the design aims for. These numbers measure the pipeline and a hand-written policy on data written by the same author; they say nothing about LLM quality. The live planner is implemented and contract-tested with a fake client. A live evaluation is pending a key and approval to spend.

Also verified locally:
- 97 automated tests, including a hostile-model red-team run and a real API process;
- the Docker Compose stack (seed → API → UI) reaches healthy;
- a Playwright browser smoke test passes at desktop and narrow widths.

## Limits and next steps

- **Run the live evaluation** on dev, freeze any prompt changes, then run holdout. Compare against the fixture numbers and record tokens, cost and latency.
- **Corroborate before submitting:** require evidence from at least two kinds before an early stop. This would raise evidence recall on cases like INC-2404 at the cost of 1–2 calls.
- **Extend the analyzers** to configuration-of-monitoring changes (INC-2417). Add the rule only after the live run, so holdout stays honest.
- **Harder data:** multi-cause and cascading incidents, noisier logs, and incidents whose cause sits outside the reported service's direct dependencies.
- **Deployment hardening:** authentication, a durable queue instead of the in-process pool, and Postgres for multi-instance idempotency.
