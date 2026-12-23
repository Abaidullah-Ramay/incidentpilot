# Product brief — IncidentPilot — Autonomous Incident Investigation Agent

## Why
Engineering teams need to correlate logs, metrics and deployment history under time pressure. A fixed single retrieval call cannot handle differing investigative paths.

## Who
On-call engineer and reviewer.

## Outcome
Investigate simulated application incidents using bounded agent tool selection, evidence gathering, hypothesis testing and a cited remediation recommendation.

## Required v1 capabilities
- Select from seeded incident scenarios and inspect simulated service map, alerts and timeline.
- Agent chooses among narrow read-only tools (query_logs, query_metrics, list_deployments, get_service_dependencies, read_runbook). Show explicit tool decisions, input validation and results, not hidden chain-of-thought.
- Track evidence, competing hypotheses, uncertainty, and stop conditions with a bounded tool budget.
- Produce structured incident report: symptoms, likely root cause, evidence IDs, confidence rationale, limitations, safe remediation proposal and handoff.
- Compare a fixed scripted baseline against agent outcomes on held-out incident scenarios.

## Non-goals
No real infrastructure, scanning or exploitation, shell command execution, deployed-service mutation, secret retrieval, production remediation or unrestricted internet.

## Experience
Design around the intended work surface, not a generic blank chat screen. Start the user on a useful fictional scenario or sample dataset; show data provenance, progress, outcomes and errors. Provide keyboard-accessible controls and sensible loading/empty/error states. Public-facing demo must make the synthetic/fixture mode visible. Use domain-appropriate layout, a clean visual hierarchy and a clear action/result relationship.

## Main demonstration
Investigate a 5xx spike after rollout where metrics point to connection saturation; show agent querying multiple sources, considering evidence and recommending reviewable remediation. Contrast an ambiguous incident.
