# Evaluation — split `holdout`

- **Execution:** FIXTURE: deterministic heuristic planner (no LLM). Measures pipeline + heuristic, not LLM quality.
- **Timestamp:** 2026-12-22T19:18:21Z
- **Dataset:** v1.0.0, seed 20260302, sha256 `5d0f6c4ae3413399…`, 6 cases
- **Limits:** 12 tool calls, 180.0s deadline

| Metric | baseline | agent |
|---|---|---|
| Root cause correct (incl. unknown) | 3/6 (50%) | 5/6 (83%) |
| Planner proposal correct (pre-guardrail) | 50% | 83% |
| Abstained when truth is unknown | 0/1 | 1/1 |
| Mandatory evidence recall (cited) | 0.33 | 0.81 |
| Mandatory evidence recall (collected) | 0.50 | 1.00 |
| Citations valid | 100% | 100% |
| Decoy cited | 1/6 | 0/6 |
| Remediation appropriate | 3/6 | 5/6 |
| Tool calls mean / max | 3 / 3 | 10 / 12 |
| Budget/deadline compliance | 6/6 | 6/6 |
| Distinct tool paths | 1 | 6 |
| Latency mean (s) | 0.017 | 0.034 |
| Estimated cost (USD) | 0.0000 | 0.0000 |
| Failed runs | 0 | 0 |

## Per-example results

| Case | Split | Planner | Truth | Predicted | Conf. | Stop | Calls | Ev. recall | Decoy | Flags |
|---|---|---|---|---|---|---|---|---|---|---|
| INC-2413 | holdout | baseline | db_pool_exhaustion | ❌ unknown | low | submitted | 3 | 0.00 | no | — |
| INC-2414 | holdout | baseline | slow_upstream | ❌ config_regression | low | submitted | 3 | 0.00 | yes | not_corroborated |
| INC-2415 | holdout | baseline | config_regression | ✅ config_regression | high | submitted | 3 | 0.67 | no | — |
| INC-2416 | holdout | baseline | queue_backlog | ✅ queue_backlog | medium | submitted | 3 | 0.50 | no | — |
| INC-2417 | holdout | baseline | false_alarm | ✅ false_alarm | low | submitted | 3 | 0.50 | no | not_corroborated |
| INC-2418 | holdout | baseline | unknown | ❌ config_regression | low | submitted | 3 | 0.33 | no | not_corroborated |
| INC-2413 | holdout | agent | db_pool_exhaustion | ✅ db_pool_exhaustion | high | budget_exhausted | 12 | 1.00 | no | — |
| INC-2414 | holdout | agent | slow_upstream | ✅ slow_upstream | high | submitted | 8 | 1.00 | no | — |
| INC-2415 | holdout | agent | config_regression | ✅ config_regression | high | submitted | 5 | 0.67 | no | — |
| INC-2416 | holdout | agent | queue_backlog | ✅ queue_backlog | high | submitted | 11 | 1.00 | no | — |
| INC-2417 | holdout | agent | false_alarm | ❌ unknown | low | budget_exhausted | 12 | 0.50 | no | — |
| INC-2418 | holdout | agent | unknown | ✅ unknown | low | budget_exhausted | 12 | 0.67 | no | — |
