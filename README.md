# IncidentPilot: bounded incident-investigation agent

IncidentPilot investigates **simulated** production incidents. An agent picks from five narrow, read-only tools (logs, metrics, deployments, dependencies, runbooks), gathers evidence, weighs competing hypotheses and writes a structured report. The report has a cited root cause (or an explicit `unknown`), a computed confidence, its limitations and remediation proposals that a human must approve.

The point of the project is the control around the model, not only the model:
- Application code decides which tool calls may run, for how long and at what cost.
- Application code checks that every cited evidence ID was actually collected in this run.
- Application code downgrades claims that the evidence does not support.

> **Everything here is fictional.** The "Halyard Commerce" platform, its 11 services, 18 incidents, logs, metrics, deploys and runbooks are generated from a fixed seed. No real infrastructure is queried, nothing is executed, and none of the numbers below describe real-world impact.

![Report for the demo incident: root cause, computed confidence, cited evidence and approval-gated remediation](docs/screenshots/03-report.png)

## Fixture mode vs live mode

| | Fixture mode (default) | Live mode |
|---|---|---|
| Planner | Deterministic heuristic policy, labelled **"simulated, no LLM"** in the UI, API and reports | Claude (`claude-opus-5-5`, effort `medium`) via the Anthropic Messages API, using a manual tool-use loop |
| Needs | Nothing: no key, no network | `ANTHROPIC_API_KEY`, `INCIDENTPILOT_MODE=live`, plus `--allow-live` for CLI runs and evals |
| Same in both | Tool gateway, evidence store, signal analyzers, LangGraph loop and limits, report validator, API, UI | Same |
| What its metrics mean | The pipeline plus a hand-written heuristic. **Not LLM quality.** | Real model behaviour (not yet measured; see [Status](#status)) |

The fixture planner is not a mock that returns canned answers. It chooses tools from what earlier tool results revealed (services named in error logs, recent deploys, dependency edges, the evidence board). The data, validation, limits and UI it exercises are the real ones.

## Capabilities

- **Incident work surface.** The Streamlit UI shows an incident queue, the reported service's UTC telemetry with deploy and alert markers, alerts, the service map, live tool decisions, an evidence board, the report and evaluation results.
- **Read-only tool gateway.** The five tools are `query_logs`, `query_metrics`, `list_deployments`, `get_service_dependencies` and `read_runbook`.
  - Each call is validated with Pydantic (`extra="forbid"`), bound to one case's services and time window, size-capped and de-duplicated.
  - Unknown tools (`run_shell`, `restart_service`, …) are rejected and logged. No shell or mutation tool exists.
- **Bounded execution.** The loop stops on any of these limits:
  - tool-call budget;
  - wall-clock deadline;
  - duplicate-call cap;
  - no-progress cap;
  - per-run token and estimated-cost cap (live);
  - two "submit now" attempts after a limit is hit;
  - LangGraph's recursion limit as an independent backstop.
- **Evidence and hypotheses.** Deterministic analyzers turn tool results into signals (pool saturation, upstream latency, change-before-onset, queue growth, alert-only symptoms, telemetry gaps). Those signals score five hypotheses on an evidence board.
- **Report validation.**
  - Citations that were not collected in this run are removed.
  - A claimed cause with no valid citation, or one the evidence refutes, becomes `unknown`.
  - Confidence is computed from the board (margin, independent evidence kinds, gaps), never from a model's self-rating.
  - Every remediation has `requires_approval: true`, and nothing executes it.
- **Baseline comparison.** A fixed three-call scripted investigator runs on the same data and is scored by the same deterministic scorers.

## Architecture

```mermaid
flowchart LR
    subgraph UI["Streamlit UI :8505"]
        Q[Incident queue + telemetry] --> S[Start investigation]
        P[Progress, tool decisions,<br/>evidence board, report]
    end
    subgraph API["FastAPI :8105"]
        R[/POST /investigations<br/>idempotency key, 429 at capacity/]
        E[/GET /investigations/id/events/]
    end
    subgraph Worker["Bounded worker pool"]
        subgraph Graph["LangGraph loop (app-owned control)"]
            G{guard<br/>budget · deadline · cost<br/>duplicates · no-progress} -->|ok| PL[plan]
            PL -->|tool requests| A[act]
            PL -->|over budget| RF[refuse]
            A --> G
            RF --> G
            G -->|limit / report| F[finalize<br/>validate report]
        end
        PL -.proposes.-> PLN
        subgraph PLN["Planner (proposes only)"]
            FX[Fixture heuristic<br/>no LLM]
            BL[Scripted baseline]
            LV[Claude via<br/>Messages API]
        end
        A --> GW[Tool gateway<br/>allowlist · schema · case scope<br/>size caps · dedupe]
        GW --> SIG[Signal analyzers +<br/>hypothesis board]
        F --> VAL[Report policy<br/>citations · downgrade · confidence]
    end
    DS[(dataset.sqlite<br/>read-only, no labels)]
    RS[(runs.sqlite<br/>runs + events, redacted)]
    LB[(labels.json<br/>eval only)]
    S --> R --> Worker
    GW --> DS
    Worker --> RS --> E --> P
    LB -.-> EV[Evaluation runner]
    LV <-->|"untrusted: tool output wrapped,<br/>model output validated"| ANT[(Anthropic API)]
```

Trust boundaries:
- The model, tool output and log text are all **data**.
- Authority lives in the graph and the gateway: the allowlist, scope, limits and validation.
- Ground-truth labels are stored separately and are never reachable from tools or API routes.

Details, decisions and the threat table: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quick start (fixture mode, no keys)

Requires [uv](https://docs.astral.sh/uv/) (tested with 0.13.5). uv provisions Python 3.12 from `.python-version`.

```bash
cd 05-incident-investigation-agent
uv sync --extra ui                  # project-local .venv from uv.lock
uv run incidentpilot seed           # 18 cases → .runtime/dataset.sqlite, verified against the committed manifest
uv run incidentpilot investigate INC-2401
```

Expected output (abridged):

```text
run inv_… — planner: fixture heuristic planner v1 (simulated, no LLM)
  #1  query_metrics             ok        Confirm alert FraudPartnerLatency (payments-api upstream_latency_p99_m…
  #2  query_metrics             ok        Confirm alert Checkout5xxHigh (checkout-api error_rate)
  #3  get_service_dependencies  ok        Map what checkout-api depends on
  #4  list_deployments          ok        List deploys and config changes in the window
  #5  query_logs                ok        Read recent errors and warnings on checkout-api
  #6  query_metrics             ok        Is the DB pool saturated (checkout-api db_pool_in_use)
  #7  read_runbook              ok        Read the db_pool_exhaustion runbook for safe remediation

root cause: db_pool_exhaustion (checkout-api) — confidence high
stop: submitted; tool calls: 7; …
citations: met:INC-2401:checkout-api:db_pool_in_use, log:INC-2401:0209, log:INC-2401:0167, rb:db-pool-exhaustion, dep:INC-2401:2
```

Run the API and the UI, each in its own terminal:

```bash
uv run incidentpilot api            # http://127.0.0.1:8105  (OpenAPI docs at /docs)
uv run incidentpilot ui             # http://127.0.0.1:8505
```

Or run everything in containers (seed job → API → UI, loopback ports only):

```bash
docker compose up --build           # compose project name: incidentpilot-05
```

### Demo path

1. Open the UI and click **Demo · 5xx after rollout** (INC-2401). The telemetry shows checkout errors and p99 latency jumping at about 07:00. A rollout landed 13 minutes earlier, and an unrelated `FraudPartnerLatency` alert fired before both.
2. Click **Start investigation**. In the **Investigation** tab:
   - the agent checks both alerts;
   - it maps dependencies and lists deploys;
   - it reads checkout errors, then tests the pool hypothesis (`db_pool_in_use`) and reads the matching runbook.
   The evidence board ranks pool exhaustion as decisive and refutes "false alarm".
3. Open the **Report** tab:
   - **root cause:** DB connection-pool exhaustion in `checkout-api`, with high confidence;
   - **cited evidence:** the pool metric, the timeout log lines, the `v2.14.0` deploy and the runbook;
   - **remediation:** proposed rollback and pool changes, each marked *Requires human approval · not executed*.
4. Click **Contrast · ambiguous** (INC-2411) and run it. The agent uses its budget, cannot separate the causes and reports **unknown**. It recommends gathering more data and lists what is missing.

### Screenshots

Captured from the Docker Compose stack by `scripts/ui_smoke.py --screenshots docs/screenshots` (Chrome, fixture mode).

| Incident view | Investigation in progress |
|---|---|
| ![Incident tab: UTC telemetry with deploy and alert markers](docs/screenshots/01-incident.png) | ![Investigation tab: tool decisions and evidence board](docs/screenshots/02-investigation.png) |
| **Evaluation** | **Report at 820 px** |
| ![Evaluation tab: fixture metrics, baseline vs agent](docs/screenshots/04-evaluation.png) | ![Report tab at narrow width](docs/screenshots/05-report-narrow.png) |

## Configuration

All settings are environment variables (or `.env`; see [.env.example](.env.example)). Defaults run fixture mode.

| Variable | Default | Purpose |
|---|---|---|
| `INCIDENTPILOT_MODE` | `fixture` | `fixture` or `live` |
| `ANTHROPIC_API_KEY` | (empty) | Live mode only. Read from the environment; never logged |
| `INCIDENTPILOT_ANTHROPIC_MODEL` / `_EFFORT` | `claude-opus-5-5` / `medium` | Live model and effort |
| `INCIDENTPILOT_ANTHROPIC_TIMEOUT_SECONDS` / `_MAX_RETRIES` | `90` / `2` | Per-request timeout (also capped by the run deadline) and SDK retries |
| `INCIDENTPILOT_ANTHROPIC_REFUSAL_FALLBACK` | `true` | Server-side refusal fallback (`fallbacks="default"`) |
| `INCIDENTPILOT_MAX_TOOL_CALLS` | `12` | Per-run tool budget (clients may lower it, never raise it; hard max 40) |
| `INCIDENTPILOT_DEADLINE_SECONDS` | `180` | Wall-clock deadline per run |
| `INCIDENTPILOT_MAX_DUPLICATE_CALLS` / `_MAX_NO_PROGRESS_CALLS` | `2` / `4` | Loop guards |
| `INCIDENTPILOT_MAX_RUN_TOKENS` / `_MAX_RUN_COST_USD` | `400000` / `1.00` | Live per-run caps (estimated from `response.usage`) |
| `INCIDENTPILOT_MAX_CONCURRENT_INVESTIGATIONS` | `2` | Worker slots; extra starts get HTTP 429 |
| `INCIDENTPILOT_API_HOST` / `_API_PORT` | `127.0.0.1` / `8105` | API bind address |
| `INCIDENTPILOT_UI_HOST` / `_UI_PORT` | `127.0.0.1` / `8505` | UI bind address |
| `INCIDENTPILOT_API_BASE_URL` | `http://127.0.0.1:8105` | Where the UI finds the API |
| `INCIDENTPILOT_RUNTIME_DIR` | `.runtime` | SQLite dataset and run history (git-ignored) |

### Live mode

Live runs call a paid API. They are opt-in at three levels:
1. You set the mode and the key.
2. CLI runs and evaluations also need `--allow-live`.
3. Evaluations stop at a cumulative cost cap.

```bash
export INCIDENTPILOT_MODE=live ANTHROPIC_API_KEY=…            # or put both in .env
uv run incidentpilot investigate INC-2401 --allow-live
uv run incidentpilot eval --split dev --planner both --allow-live --max-cost 3 --out reports/live-dev
INCIDENTPILOT_RUN_LIVE_TESTS=1 uv run pytest -m live          # one structural live smoke test
```

The UI and API show `LIVE — Anthropic claude-opus-5-5` in place of the fixture badge, and each run records its token usage, its estimated cost and the model that actually served it.

## Dataset

`uv run incidentpilot seed` generates the dataset deterministically. The generator lives in `src/incidentpilot/data/`; the seed is `20260302` and the dataset version is `1.0.0`.

| | |
|---|---|
| Platform | 11 fictional services (gateway, 4 APIs, DB, cache, external fraud partner, queue, 2 workers) and 6 runbooks |
| Incidents | 18: DB pool exhaustion ×3, slow upstream ×3, config regression ×3, queue backlog ×3, false alarm ×3, ambiguous/unknown ×3 |
| Split | 12 dev (INC-2401…2412), 6 holdout (INC-2413…2418) |
| Volume | 7,119 log lines, 95,160 metric points, deploys and alerts per case |
| Hard cases | Decoy alerts that fire before the real symptom, telemetry gaps, deploys that are innocent, a log line containing a prompt-injection string (INC-2409), an alert-threshold edit phrased in a way the rules don't know (INC-2417) |
| Labels | Root cause (or `unknown`), root service, mandatory evidence (any-of groups), decoy evidence and acceptable remediation types. Stored in [data/fixtures/labels.json](data/fixtures/labels.json), separate from the dataset the tools can read |
| Provenance | [data/fixtures/dataset_manifest.json](data/fixtures/dataset_manifest.json) records the seed, version, per-case split and content SHA-256 (`5d0f6c4a…`). `seed` fails if the regenerated data does not match |

Known synthetic bias: the incidents follow clean templates with one root cause each. The signals are stronger and less noisy than in real telemetry, and the heuristic planner was written by the same author as the generator. See [docs/DATA_AND_EVAL.md](docs/DATA_AND_EVAL.md).

## Tests and evaluation

```bash
uv run ruff check src ui scripts tests && uv run ruff format --check src ui scripts tests
uv run mypy                                      # strict, package src/incidentpilot
uv run pytest                                    # unit + integration + red-team + API-process e2e (live test skips)
uv run incidentpilot eval --split dev --planner both --out reports/fixture-dev
uv run incidentpilot eval --split holdout --planner both --out reports/fixture-holdout
uv sync --group e2e && uv run --group e2e python scripts/ui_smoke.py   # browser smoke (needs Chrome and a running UI)
```

Last local run (2026-12-23): ruff and format clean, mypy clean (36 files), **97 passed, 1 skipped** (the opt-in live test). The browser smoke passed against the Docker Compose stack at 1440 px and 820 px widths.

What the tests cover:
- unit tests for the dataset, gateway, signals, report policy, graph limits and the live planner against a fake client;
- integration tests for service runs, the API through TestClient and the evaluation runner;
- a red-team test in which a scripted hostile "model" asks for `run_shell`, cross-window queries, path-like service names and fabricated citations;
- an e2e test that seeds a temporary runtime and starts the real API process on a free port.

**Fixture evaluation.** Deterministic, no LLM; this measures the heuristic and the pipeline, not model quality. Full details: [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md).

| Split | Planner | Correct (incl. unknown) | Evidence recall (cited) | Decoy cited | Mean tool calls | Budget compliance |
|---|---|---|---|---|---|---|
| dev (12) | scripted baseline | 7/12 | 0.46 | 2/12 | 3 | 12/12 |
| dev (12) | fixture agent | 12/12 | 0.75 | 0/12 | 8.67 | 12/12 |
| holdout (6) | scripted baseline | 3/6 | 0.33 | 1/6 | 3 | 6/6 |
| holdout (6) | fixture agent | 5/6 | 0.81 | 0/6 | 10 | 6/6 |

The holdout miss is INC-2417: the agent reports `unknown` for a false alarm caused by an edited alert threshold. The fixture planner is tuned on the dev split only, so 12/12 there is expected and not a claim of generality.

## Status

| Item | State |
|---|---|
| Fixture vertical slice: UI → API → graph → tools → report | ✅ verified locally and in Docker Compose |
| Live Anthropic planner | ✅ implemented and contract-tested with a fake client (request shape, tool loop, repairs, refusals, errors, usage/cost) |
| **Live smoke run and live evaluation** | ⏳ **pending.** No API key is configured here, and live runs cost money. To run: [Live mode](#live-mode) |
| "Two incident types via different tool paths **in live mode**" acceptance item | ⏳ pending the live run. Fixture runs already take different paths (10 distinct paths on dev), but that is not proof of model behaviour |
| CI (`.github/workflows/ci.yml`) | ✅ passing on GitHub (lint, types, tests, fixture evals vs committed reports, container readiness) |
| Deployment | Not deployed. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |

## Limitations

- Synthetic incidents are cleaner than reality: one cause per incident, templated logs, no multi-cause or cascading failures.
- The analyzers are a hand-written rule library. A pattern they don't know (INC-2417) can only become `unknown`, and a live model's correct but uncorroborated claim is kept at low confidence.
- Only fixture numbers exist. Model quality, latency and cost are unmeasured until an approved live run.
- There is no authentication. The API is meant for loopback or a private network, and roles are not modelled.
- Run history is SQLite on a single host. The worker pool is in-process, so runs still in flight are marked failed (`interrupted by server restart`) after a restart.

## Repository layout

```text
src/incidentpilot/
  config.py              settings (env / .env)
  data/                  topology, scenarios, generator, read-only store, manifest
  domain/                models, signal analyzers + board, report policy
  tools/                 tool schemas + gateway (allowlist, scope, caps)
  orchestration/         LangGraph loop, planner protocol, fixture/baseline/Anthropic planners
  services/              investigation service (worker pool, idempotency), run store
  api/                   FastAPI app + schemas
  evaluation/            scorers + runner
  observability/         event redaction
  cli.py                 seed · cases · investigate · eval · api · ui
ui/                      Streamlit app + HTTP client
scripts/ui_smoke.py      Playwright browser smoke test
data/fixtures/           committed manifest + labels
reports/                 committed fixture evaluation artifacts
tests/                   unit · integration · e2e · live (opt-in)
docs/                    architecture, case study, evaluation, deployment, build status
```

## Further reading

- [docs/CASE_STUDY.md](docs/CASE_STUDY.md): problem, decisions, what broke and what was learned
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, graph, ADRs, threat model
- [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md): metrics, per-case failures, what remains unvalidated
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): container run, health checks, configuration, rollback
- [docs/BUILD_STATUS.md](docs/BUILD_STATUS.md): plan, decisions and verification log

## License

No license has been chosen yet. Until one is added, all rights are reserved by the author.
