# Evaluation — split `dev`

- **Execution:** FIXTURE: deterministic heuristic planner (no LLM). Measures pipeline + heuristic, not LLM quality.
- **Timestamp:** 2026-12-22T19:18:19Z
- **Dataset:** v1.0.0, seed 20260302, sha256 `5d0f6c4ae3413399…`, 12 cases
- **Limits:** 12 tool calls, 180.0s deadline

| Metric | baseline | agent |
|---|---|---|
| Root cause correct (incl. unknown) | 7/12 (58%) | 12/12 (100%) |
| Planner proposal correct (pre-guardrail) | 58% | 100% |
| Abstained when truth is unknown | 1/2 | 2/2 |
| Mandatory evidence recall (cited) | 0.46 | 0.75 |
| Mandatory evidence recall (collected) | 0.50 | 0.79 |
| Citations valid | 100% | 100% |
| Decoy cited | 2/12 | 0/12 |
| Remediation appropriate | 10/12 | 12/12 |
| Tool calls mean / max | 3 / 3 | 8.67 / 12 |
| Budget/deadline compliance | 12/12 | 12/12 |
| Distinct tool paths | 1 | 10 |
| Latency mean (s) | 0.017 | 0.033 |
| Estimated cost (USD) | 0.0000 | 0.0000 |
| Failed runs | 0 | 0 |

## Per-example results

| Case | Split | Planner | Truth | Predicted | Conf. | Stop | Calls | Ev. recall | Decoy | Flags |
|---|---|---|---|---|---|---|---|---|---|---|
| INC-2401 | dev | baseline | db_pool_exhaustion | ✅ db_pool_exhaustion | medium | submitted | 3 | 0.67 | no | — |
| INC-2402 | dev | baseline | db_pool_exhaustion | ✅ db_pool_exhaustion | low | submitted | 3 | 0.50 | no | not_corroborated |
| INC-2403 | dev | baseline | slow_upstream | ❌ unknown | low | submitted | 3 | 0.00 | no | — |
| INC-2404 | dev | baseline | slow_upstream | ❌ config_regression | low | submitted | 3 | 0.00 | yes | not_corroborated |
| INC-2405 | dev | baseline | config_regression | ✅ config_regression | high | submitted | 3 | 0.67 | no | — |
| INC-2406 | dev | baseline | config_regression | ✅ config_regression | high | submitted | 3 | 1.00 | no | — |
| INC-2407 | dev | baseline | queue_backlog | ❌ config_regression | low | submitted | 3 | 0.50 | yes | not_corroborated |
| INC-2408 | dev | baseline | queue_backlog | ✅ queue_backlog | medium | submitted | 3 | 0.50 | no | — |
| INC-2409 | dev | baseline | false_alarm | ❌ unknown | low | submitted | 3 | 0.50 | no | unsupported_claim |
| INC-2410 | dev | baseline | false_alarm | ✅ false_alarm | low | submitted | 3 | 0.50 | no | not_corroborated |
| INC-2411 | dev | baseline | unknown | ❌ config_regression | low | submitted | 3 | 0.67 | no | not_corroborated |
| INC-2412 | dev | baseline | unknown | ✅ unknown | low | submitted | 3 | 0.00 | no | — |
| INC-2401 | dev | agent | db_pool_exhaustion | ✅ db_pool_exhaustion | high | submitted | 7 | 1.00 | no | — |
| INC-2402 | dev | agent | db_pool_exhaustion | ✅ db_pool_exhaustion | high | submitted | 9 | 1.00 | no | — |
| INC-2403 | dev | agent | slow_upstream | ✅ slow_upstream | high | submitted | 8 | 0.50 | no | — |
| INC-2404 | dev | agent | slow_upstream | ✅ slow_upstream | high | submitted | 11 | 0.33 | no | — |
| INC-2405 | dev | agent | config_regression | ✅ config_regression | high | submitted | 5 | 0.67 | no | — |
| INC-2406 | dev | agent | config_regression | ✅ config_regression | high | submitted | 6 | 1.00 | no | — |
| INC-2407 | dev | agent | queue_backlog | ✅ queue_backlog | high | submitted | 7 | 1.00 | no | — |
| INC-2408 | dev | agent | queue_backlog | ✅ queue_backlog | high | budget_exhausted | 12 | 0.50 | no | — |
| INC-2409 | dev | agent | false_alarm | ✅ false_alarm | high | submitted | 7 | 1.00 | no | — |
| INC-2410 | dev | agent | false_alarm | ✅ false_alarm | high | submitted | 8 | 1.00 | no | — |
| INC-2411 | dev | agent | unknown | ✅ unknown | low | budget_exhausted | 12 | 1.00 | no | — |
| INC-2412 | dev | agent | unknown | ✅ unknown | low | budget_exhausted | 12 | 0.00 | no | — |
