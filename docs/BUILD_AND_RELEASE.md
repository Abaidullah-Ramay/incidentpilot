# Implementation plan & release criteria — IncidentPilot — Autonomous Incident Investigation Agent

Follow CLAUDE.md and .claude/rules. In a fresh repo, create docs/BUILD_STATUS.md with plan, checkboxes, actual decisions and test results. Update after each milestone; keep the user informed of material blockers. Do not stop after a plan; proceed to implementation.

## Milestones
1. Scope and design: read all guide files; inspect tools/environment; choose supported stable packages; write a thin architecture ADR, external service needs, threat/guardrail list, route/graph contracts and exact run commands. Confirm no paid service starts without approval.
2. Local foundations: initialize project-local packaging, lockfile, config, .env.example, safe logging, test/lint config, schema/domain models, deterministic seed data and data tests. Create a fake adapter that exercises actual domain logic; avoid meaningless hardcoded "success".
3. Vertical slice: implement end-to-end fixture flow from sample input through domain, data/tools/orchestration and UI/API. Validate at least one meaningful success and failure.
4. Core feature implementation: refine architecture to the actual project-specific requirements, including real provider or real protocol adapters, state management, guardrails, evidence and budget/time controls. Document live config prerequisites; test available contracts. Expand UI into a polished task-oriented work surface, including progress and errors.
5. Evaluation and red-team-style negative tests: implement spec metrics and data split; run deterministic tests and fixture evaluation; if the user authorizes actual provider usage, run a separately labeled live benchmark under limits. Investigate failures honestly.
6. Delivery: run lint, format check, type check, unit/integration/e2e smoke, seed and eval from clean project context. Add one straightforward local setup path and Docker/Compose if beneficial, CI with no paid/external LLM calls, deployment/runbook and actual case study; capture real screenshots/demo only when app runs. Review dependencies, secrets and repository contents. Do NOT push or deploy unless separately requested.

## Project-specific acceptance checklist
- Agent investigates two different incident types via meaningfully different tool paths in live mode (fixture replay is not proof).
- No shell or mutation tools are registered; out-of-scope case access rejected by tool layer.
- Agent halts within configured tool-call budget/deadline; repeated calls are bounded.
- Insufficient-evidence case must report unknown rather than assert cause.
- Every final citation refers to collected, case-scoped evidence.

## Demonstration script
Investigate a 5xx spike after rollout where metrics point to connection saturation; show agent querying multiple sources, considering evidence and recommending reviewable remediation. Contrast an ambiguous incident.

## Definition of done (every project)
- [ ] All required v1 features implemented or explicitly marked incomplete with reason and next step; no fake features, placeholder UI or undisclosed mocks.
- [ ] Independent startup from current project, documented dependency lock and clean environment; local data generated with one documented command and no keys required.
- [ ] Real adapter implemented, and live/protocol smoke result documented; if unavailable, clear setup instructions plus reason live verification is pending.
- [ ] Readable modular code, appropriate typing and useful docstrings/comments about design rationale, errors and invariants.
- [ ] Provider secrets only via env/config; .env.example dummy placeholders; local-only fixture state, limits and safe error handling.
- [ ] Actual test commands/results; no known failing required deterministic tests; if blocked, identify blockers explicitly. GitHub Actions workflow runs checks deterministically from clean checkout.
- [ ] Honest evaluation report with actual values, config, sample count, split and failure examples; no fake metrics or untested business claims.
- [ ] Professional UI/task flow tested at desktop and reasonable narrow width when browser available; status/empty/error states visible.
- [ ] Final README includes actual architecture diagram, setup steps tested, examples, tests, configuration, fixture/live distinction, limitations, and screenshots if actually recorded. No dead links.
- [ ] docs/CASE_STUDY.md describes problem, your decisions, architecture, evidence, actual outcomes and limits. docs/DEPLOYMENT.md includes environment requirements and practical deployment/health/rollback notes; no "deployed" claim unless verified.
- [ ] Repository does not depend on sibling dirs; no generated caches/secrets, copyrighted proprietary assets or paid services started; license not added without user's selection.
- [ ] End with a concise implementation summary, verified commands/results, known gaps and recommended next step. Do not initialize/push parent repo or publish without follow-up.
