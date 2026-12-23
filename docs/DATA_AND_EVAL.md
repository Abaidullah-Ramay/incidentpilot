# Data and evaluation — IncidentPilot — Autonomous Incident Investigation Agent

## Data source and synthetic scenario
Generate 18 local incident cases with synthetic logs/time-series, dependency graph, deployments and runbooks. Include DB connection-pool exhaustion, slow upstream, configuration regression, queue backlog, false alarms, and ambiguous cases. Intentionally correlate some misleading alerts. Keep 12 dev, 6 held-out; labels include root cause or unknown, mandatory evidence IDs, acceptable next steps, and irrelevant decoys.

Add a seed script or small auditable generated assets to the repository. Use fixed random seed and fixed scenario reference date/time; preserve schema/format, stable IDs, label provenance and version/hash. Never depend on another project, private data, employer data, or downloaded customer data. Document the generating assumptions and known synthetic bias. Keep dev/holdout isolated; do not tune prompts against holdout. Make setup work with no API keys. If generated data are ignored, regenerate them on clean start.

## Evaluation protocol and proposed targets
Measure root-cause agreement including unknown, support of cited evidence, tool-call efficiency and bounded termination. Compare fixed-baseline vs agent on same holdout. Targets: >=0.75 correct/appropriately unknown classifications and 100% stop-budget compliance. Report actual sample size, costs and errors.

Targets above are acceptance goals for measured runs, not achieved results. Report actual results (including underperformance). Use deterministic labels and scorers where possible, separate optional real-model execution from fixture CI; clearly label every mode. Preserve test failures for analysis and support reproducible evaluation via documented command. For each run include timestamp, dataset/version/split, sample count, implementation config, model/provider, latency, usage/cost if known, and error breakdown. Record unknown metrics as unavailable rather than zero. Do not publish or infer business-impact metrics from synthetic data.

## Required evaluation report artifacts (generate during build)
- Machine-readable metrics + per-example result artifacts (redacted; small representative outputs may be committed, large runtime output ignored).
- A readable table with denominators and actual results, comparison to the specified baseline where relevant, at least 2 failure/edge cases with discussion (or state none were observed).
- Evaluation command(s) and seed command(s) verified from project root; configuration and current dataset hash/version.
- A note explaining whether results come from live providers, local actual model inference or fixture execution and what remains unvalidated.

---

## Implementation notes (as built)

- **Generator:** `src/incidentpilot/data/` (`topology.py` platform, `scenarios.py` 18 declarative specs, `generator.py` rendering).
  - Seed `20260302` and `DATASET_VERSION = "1.0.0"`; each case uses `random.Random(seed*100 + index)`.
  - Random draws continue inside telemetry gaps, so adding a gap does not shift later values.
- **Assumptions:**
  - Each case spans onset − 60 min to onset + 45 min at 1-minute metric resolution.
  - Metric noise is Gaussian around service baselines.
  - Incident effects are additive or multiplicative ramps on named metrics.
  - Log lines are templated bursts plus background INFO traffic.
  - Case windows never overlap (a test checks this).
- **Mix:** classes are 3 cases each. Dev holds 2 of each class; holdout holds 1 of each, with different services or phrasings.
  - Ambiguous cases are labelled `unknown` because the data really cannot separate two causes (for example, a deploy and an upstream slowdown starting together with a telemetry gap).
- **Labels:** `data/fixtures/labels.json`. Each case has the root cause, the root service, mandatory evidence as any-of groups of concrete IDs, decoy IDs, acceptable remediation types and a one-line rationale.
  - Labels are resolved from selectors at generation time, so they always point at real IDs.
  - They are never written to `dataset.sqlite`.
- **Provenance:** `data/fixtures/dataset_manifest.json` holds the version, seed, per-case split and content SHA-256. `incidentpilot seed` regenerates the data and refuses a mismatch, and `/readyz` reports the same check.
- **Known synthetic bias:**
  - single-cause incidents;
  - signals cleaner than production;
  - templated log phrasing;
  - generator, analyzers and fixture heuristic were all written by the same author, so fixture scores overstate what an independent system would achieve;
  - no multi-tenant or cascading failures.
- **Evaluation:** `incidentpilot eval` (see `docs/EVALUATION_REPORT.md` for current results, configuration and failure analysis). Live runs need `--allow-live` and stop at `--max-cost`. Unknown costs are reported as unavailable, never as 0.
