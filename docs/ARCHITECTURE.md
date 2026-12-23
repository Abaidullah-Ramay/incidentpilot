# Architecture guide — IncidentPilot — Autonomous Incident Investigation Agent

## Proposed stack
Python, FastAPI, LangGraph, Pydantic, synthetic log/metrics store (SQLite or JSON), Streamlit; optional tracing adapters.

UI / API: Streamlit; FastAPI. Assigned local API/UI ports: 8105 / 8505. Make configurable. Verify current official docs for the chosen stable versions. This is a design starting point; if an alternative materially improves fit, document the reason before changing.

## System flow
User incident → scope and budget checks → agent selects allowed read-only tool → normalize tool result → update evidence/hypotheses → loop while useful and budget remains → report → validate citation IDs/uncertainty → user review.

## Core technical design
Agent state includes case_id, evidence entries, tool call count, cost budget if known, deadline, report fields. Tools are narrow domain query functions scoped to current incident; validate time windows and result limits; no shell. Route repeated/no-progress tool calls to stop. Log tool calls and structured decision summaries (not private chain-of-thought). If evidence does not distinguish root causes, explicitly report unknown. Recommendation only; implementation is outside v1.

## Interface sketch
GET /cases, GET /cases/{id}/timeline, POST /investigations, GET /investigations/{id}, GET /investigations/{id}/events; /healthz, /readyz.

Finalize request/response schemas, error format, authentication/simulation boundaries, state IDs and concurrency behavior in implementation. Document actual OpenAPI or MCP interfaces. Expose safe readiness/liveness probes when meaningful. API route names are suggestions, not a contract with external systems.

## Suggested directory structure to adapt
```text
05-incident-investigation-agent/
  CLAUDE.md
  README.md
  .claude/rules/
  .github/workflows/ci.yml
  docs/
    ARCHITECTURE.md  # actual diagram and decisions (update existing guide)
    BUILD_STATUS.md
    CASE_STUDY.md
    EVALUATION_REPORT.md
    DEPLOYMENT.md
  src/<python_package>/
    config.py
    domain/          # policies, types, core business operations
    orchestration/   # workflow / agent / protocol / run state as relevant
    adapters/        # provider, storage, protocol integration
    services/        # use cases and dependency boundaries
    api/             # app factory, routes, schemas, errors; where needed
    observability/   # events, traces, telemetry; keep small
  frontend/          # Next.js/TypeScript if selected, or Streamlit UI
  scripts/           # seed, smoke, evaluation scripts or documented CLI
  data/fixtures/     # small source fixtures or reproducible generators
  tests/
    unit/
    integration/
    e2e/
  pyproject.toml
  <dependency lockfile>
  .env.example
  .gitignore
  Dockerfile / compose.yaml (only if needed)
```

Avoid empty directories or excess layers; trim this to the real design. Keep Python imports rooted in the project package; use a tested install command. The existing docs/ARCHITECTURE.md file can evolve to represent the actual architecture rather than creating a case-only duplicate.

## Provider / secrets configuration
Prefer an explicit adapter interface with a deterministic fixture implementation and a live implementation. Document exact environment variables (e.g., execution mode, API base URL, model ID, project-scoped provider key as appropriate), not actual values. Fixture execution is default and must not make external network calls for model work. Live integrations require explicit configuration; show clear errors for missing creds. If real credentials or models are unavailable, implement and contract-test the integration and honestly mark live smoke as pending. Follow guardrail rules and record the actual limits in README.

## Decisions to record
State model/schema, data persistence, provider choice/versions, interface contracts, retry and timeout limits, security policy, evaluation and deployment trade-offs. Add actual architecture Mermaid diagram with components, graph/agent/tool decisions and trust boundaries. Ensure diagram agrees with code.

---

# As built (2026-12-23)

The sections above are the original design brief and are kept as the requirement record. This section describes the code as it exists now.

## Components

| Layer | Module | Responsibility |
|---|---|---|
| Data | `data/topology.py`, `data/scenarios.py`, `data/generator.py` | Fictional platform, 18 scenario specs, deterministic rendering (seed `20260302`) |
| | `data/store.py` | Read-only `CaseRepository` over `dataset.sqlite` (`mode=ro` URI, parameterised queries, escaped `LIKE`). Labels are loaded by a separate function used only by evaluation |
| | `data/manifest.py` | Committed manifest and labels; `seed` fails if the content hash differs |
| Domain | `domain/models.py` | Pydantic models: evidence, report draft (`extra="forbid"`), final report, `requires_approval: Literal[True]` |
| | `domain/signals.py` | Regex/metric analyzers → signals → hypothesis board (score, margin, decisive) |
| | `domain/report_policy.py` | Citation filtering, claim downgrade, computed confidence, stop-reason limitations |
| Tools | `tools/schemas.py`, `tools/gateway.py` | Five tool schemas; gateway with allowlist, validation, case scope, output caps, dedupe, evidence normalisation |
| Orchestration | `orchestration/graph.py` | LangGraph `StateGraph` and run limits |
| | `orchestration/planners/` | `FixturePlanner`, `BaselineInvestigator`, `AnthropicPlanner`, shared `draft_from_board`, pricing table |
| Services | `services/investigations.py` | Planner selection, limits, bounded `ThreadPoolExecutor` + semaphore, idempotent start |
| | `services/run_store.py` | `runs.sqlite` (WAL): runs and ordered events, payloads redacted before storage |
| API | `api/app.py`, `api/schemas.py` | FastAPI routes, one error envelope `{"error": {code, message, details}}` |
| Evaluation | `evaluation/scoring.py`, `evaluation/runner.py` | Deterministic scorers; runner writes `metrics.json`, `results.jsonl` and `report.md` |
| UI | `ui/app.py`, `ui/api_client.py` | Streamlit over HTTP only; no direct service imports |

## Investigation graph

```mermaid
stateDiagram-v2
    [*] --> guard
    guard --> plan: within limits
    guard --> finalize: hard limit (deadline, cost/tokens) or forced attempts used up
    plan --> act: tool requests that fit the budget
    plan --> refuse: requests over budget (recorded, not executed)
    plan --> finalize: report submitted / planner gave up
    act --> guard: results → evidence → signals → board
    refuse --> guard
    finalize --> [*]: validate_report → IncidentReport
```

- `guard` checks the deadline, token and cost caps first. These are hard stops, and no further planner call is made.
- Soft limits (budget spent, repeated calls, no progress) set `force_report`. The planner gets at most `MAX_FINAL_ATTEMPTS = 2` chances to submit. After that, `finalize` builds a guardrail report (`fallback_draft`, always `unknown`).
- Every tool request that reaches the gateway counts against the budget, including rejected and duplicate ones. A model cannot probe for free.
- `recursion_limit = 3 × (max_tool_calls + 6) + 5` is an independent backstop. Hitting it is caught and turned into a guardrail report.
- Events emitted per run: `run_started`, `planner_decision`, `tool_call`, `tool_result`, `board_updated`, `limit_reached`, `evidence`, `report` (plus `error` from the service on a crash).

## Live planner (Anthropic Messages API)

- **Request settings:** model `claude-opus-5-5`, `output_config.effort="medium"`. Thinking is omitted, so the model runs adaptive thinking with empty display; reasoning is never shown or stored.
- **Caching and fallback:** top-level `cache_control: ephemeral`, plus server-side refusal fallback (`betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`). The fallback can be disabled.
- **Manual tool loop:** the model proposes `tool_use` blocks, and the graph decides whether each one runs. The conversation is append-only, and assistant content is passed back unchanged.
- **Untrusted input:**
  - the case brief is sent inside `<case_brief>`;
  - each tool result is wrapped in `<tool_output untrusted="true">` and capped at 6,000 characters;
  - a budget status line follows each round.
- **Final report:** `submit_report` is a tool whose schema is the `ReportDraft` model. An invalid draft gets a schema-error `tool_result` and at most two repair calls, then `planner_failed`. Text-only answers are nudged in the same way.
- **Timeouts and errors:**
  - per-request timeout = min(configured timeout, remaining run deadline);
  - no call is made with ≤ 1 s left;
  - SDK retries are capped at 2;
  - typed SDK exceptions map to stop reasons, and `refusal` maps to `provider_refusal`.
- **Usage and cost:** usage is summed from `response.usage`, including cache read and write tokens. Cost is estimated with a local price table. An unpriced served model makes cost `unknown` rather than 0.

## Decisions (ADRs)

1. **The graph owns control and the planner only proposes.** Budgets, scope, citations and confidence are enforced in code, so a prompt cannot grant privileges.
2. **One planner protocol with three implementations.** The same gateway, analyzers, validator, API and UI are exercised in every mode. The fixture planner is clearly labelled "simulated, no LLM".
3. **Manual Messages API loop, not the SDK tool runner or Managed Agents.** The product needs per-call authorisation, case scoping and budget refusal inside the app. A hosted sandbox adds nothing for read-only local tools.
4. **Stable evidence IDs:** `log:INC-2401:0209`, `met:INC-2401:checkout-api:db_pool_in_use`, `dep:INC-2401:2`, `gap:…`, `nodep:…`, `edge:a>b`, `rb:db-pool-exhaustion`. Labels can name mandatory and decoy evidence deterministically, and citations are checked by set membership.
5. **Confidence is computed, never self-rated.**
   - HIGH needs a decisive board (score ≥ 4, margin ≥ 2), at least two independent evidence kinds cited and no telemetry gap.
   - MEDIUM needs score ≥ 3.
   - Otherwise LOW, with a `not_corroborated` flag.
6. **SQLite for everything local:** a read-only dataset, a WAL run store and a separate `eval_runs.sqlite`. Zero setup, and the files are git-ignored and regenerable.
7. **The UI talks HTTP only.** The API is the single boundary. The UI polls `/events?after=` inside a `st.fragment`.
8. **No strict tool schemas.** Inputs are validated server-side with Pydantic. Invalid input is returned as an `is_error` tool result and still counts against the budget.
9. **Clients can lower the tool budget but never raise it.** Live token and cost caps apply per run, and evaluation adds a cumulative cost cap.

## Threats and controls

| Threat | Control | Residual risk |
|---|---|---|
| Model requests shell/mutation | Only 5 read-only tools + `submit_report` exist; unknown names rejected and logged | None in-app; nothing executes remediation |
| Cross-case or out-of-scope reads | Gateway bound to one case: services and windows checked, `extra="forbid"`, 4 KB argument cap | Within-case reads are unrestricted by design |
| Prompt injection in logs | Output wrapped as untrusted data; system prompt says so; authority is in code | A model may still be *misled* in its reasoning; the validator limits the impact on the report |
| Runaway loops and cost | Budget, deadline, duplicates, no-progress, token and cost caps, forced-attempt cap, recursion limit, concurrency cap (429) | Cost is an estimate from a local price table |
| Fabricated citations | Uncollected IDs removed; unsupported or refuted claims → `unknown` | A real but weak citation can keep a claim at LOW confidence |
| Secrets in logs/events | Key only from env (`SecretStr`); payloads redacted (`sk-ant-…`, `key=value`, e-mails, secret-named keys) before storage | Redaction is pattern-based |
| Unauthenticated API | Binds loopback by default; Compose publishes to `127.0.0.1` only | No auth or roles. Do not expose publicly |
| Duplicate submissions | `Idempotency-Key` header; check-and-insert under a process lock; `UNIQUE` column in `runs.sqlite` | Across several API processes, a racing duplicate would hit the constraint as an error instead of receiving the existing run |
