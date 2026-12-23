"""Deterministic synthetic dataset generator.

Renders every ``Scenario`` into concrete rows (metric points, logs, deployments, alerts) and resolves label selectors
into concrete evidence IDs. Same seed + same code ⇒ byte-identical rows ⇒ identical content hash, which the committed
manifest (``data/fixtures/dataset_manifest.json``) pins and a test verifies.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from incidentpilot.data.scenarios import SCENARIOS, LogBurst, MetricEffect, Scenario
from incidentpilot.data.topology import EDGES, RUNBOOKS, SERVICES, MetricSpec
from incidentpilot.domain.models import GroundTruth, RemediationType

DATASET_VERSION = "1.0.0"
DEFAULT_SEED = 20260302


def iso(ts: datetime) -> str:
    """Canonical timestamp format used in the store and evidence (UTC, second precision, ``Z`` suffix)."""
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class GeneratedDataset:
    cases: list[dict[str, Any]] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    logs: list[dict[str, Any]] = field(default_factory=list)
    metric_points: list[tuple[str, str, str, str, float]] = field(default_factory=list)
    deployments: list[dict[str, Any]] = field(default_factory=list)
    labels: list[GroundTruth] = field(default_factory=list)

    def content_hash(self) -> str:
        """SHA-256 over a canonical serialisation of every generated row (dataset provenance)."""
        h = hashlib.sha256()
        for part in (self.cases, self.alerts, self.logs, self.metric_points, self.deployments):
            h.update(json.dumps(part, sort_keys=True, separators=(",", ":")).encode())
        h.update(json.dumps([lbl.model_dump(mode="json") for lbl in self.labels], sort_keys=True).encode())
        h.update(json.dumps([r.model_dump(mode="json") for r in RUNBOOKS], sort_keys=True).encode())
        h.update(json.dumps([e.model_dump(mode="json") for e in EDGES], sort_keys=True).encode())
        return h.hexdigest()


# Benign background chatter per service; makes logs realistic and forces the agent to filter.
_BACKGROUND_INFO = (
    "GET /healthz 200 in {ms2}ms",
    "request completed in {ms2}ms (request_id={rid})",
    "cache refresh completed ({n} keys)",
    "scheduled job heartbeat ok",
)
_BACKGROUND_WARN = (
    "slow query on table cart_items ({ms}ms)",
    "retrying cache get (attempt 2)",
    "client disconnected before response was written",
)


def _metric_value(spec: MetricSpec, effects: list[MetricEffect], minute: int, rng: random.Random) -> float:
    value = spec.baseline
    for eff in effects:
        if minute < eff.start or (eff.end is not None and minute > eff.end):
            continue
        if eff.shape == "ramp" and eff.ramp > 0:
            frac = min(1.0, (minute - eff.start + 1) / eff.ramp)
            value = spec.baseline + (eff.value - spec.baseline) * frac
        else:
            value = eff.value
    if spec.noise:
        value *= 1 + rng.gauss(0, spec.noise)
    value = max(0.0, value)
    if spec.capacity is not None:
        value = min(value, spec.capacity)
    return round(value, 4)


def _fill(template: str, service: str, rng: random.Random) -> str:
    pool = next((m.capacity for m in SERVICES[service].metrics if m.name == "db_pool_in_use"), None) or 40
    values = {
        "ms": rng.randint(800, 5000),
        "ms2": rng.randint(3, 180),
        "n": rng.randint(1, 99),
        "max": int(pool),
        "rid": f"{rng.getrandbits(32):08x}",
        "a": rng.randint(1, 3),
        "k": rng.randint(5, 20),
        "q": rng.randint(30, 140),
        "r": rng.randint(1, 15),
        "m": rng.randint(2, 6),
        "s": rng.randint(300, 900),
    }
    if "in_use={n}/{max}" in template:
        values["n"] = int(pool)
    return template.format_map(values)


def _render_case(index: int, sc: Scenario, seed: int, out: GeneratedDataset) -> None:
    rng = random.Random(seed * 100 + index)
    minutes = range(-60, 46)
    effects_by_series: dict[tuple[str, str], list[MetricEffect]] = {}
    for eff in sc.effects:
        effects_by_series.setdefault((eff.service, eff.metric), []).append(eff)
    gaps = {(g.service, g.metric): (g.start, g.end) for g in sc.gaps}

    for svc in SERVICES.values():
        for spec in svc.metrics:
            effs = effects_by_series.get((svc.name, spec.name), [])
            gap = gaps.get((svc.name, spec.name))
            for minute in minutes:
                value = _metric_value(spec, effs, minute, rng)  # draw even inside gaps to keep RNG stream stable
                if gap and gap[0] <= minute <= gap[1]:
                    continue
                ts = iso(sc.onset + timedelta(minutes=minute))
                out.metric_points.append((sc.case_id, svc.name, spec.name, ts, value))

    raw_logs: list[tuple[str, str, str, str, str]] = []  # ts, service, level, message, tag
    for svc in SERVICES.values():
        if svc.external:
            continue
        minute = -60 + rng.randint(0, 3)
        while minute <= 45:
            second = rng.randint(0, 59)
            ts = iso(sc.onset + timedelta(minutes=minute, seconds=second))
            if rng.random() < 0.1:
                raw_logs.append((ts, svc.name, "WARN", _fill(rng.choice(_BACKGROUND_WARN), svc.name, rng), ""))
            else:
                raw_logs.append((ts, svc.name, "INFO", _fill(rng.choice(_BACKGROUND_INFO), svc.name, rng), ""))
            minute += rng.randint(2, 4)

    for burst in sc.logs:
        _render_burst(sc, burst, rng, raw_logs)

    raw_logs.sort()
    tag_to_ids: dict[str, list[str]] = {}
    for seq, (ts, service, level, message, tag) in enumerate(raw_logs, start=1):
        log_id = f"log:{sc.case_id}:{seq:04d}"
        out.logs.append(
            {
                "log_id": log_id,
                "case_id": sc.case_id,
                "ts": ts,
                "service": service,
                "level": level,
                "message": message,
                "tag": tag,
            }
        )
        if tag:
            tag_to_ids.setdefault(tag, []).append(log_id)

    dep_tags: dict[str, str] = {}
    for n, dep in enumerate(sorted(sc.deploys, key=lambda d: d.offset), start=1):
        dep_id = f"dep:{sc.case_id}:{n}"
        out.deployments.append(
            {
                "deployment_id": dep_id,
                "case_id": sc.case_id,
                "service": dep.service,
                "version": dep.version,
                "deployed_at": iso(sc.onset + timedelta(minutes=dep.offset)),
                "summary": dep.summary,
                "config_changes": json.dumps(dep.config_changes, sort_keys=True),
                "tag": dep.tag,
            }
        )
        if dep.tag:
            dep_tags[dep.tag] = dep_id

    for n, alert in enumerate(sc.alerts, start=1):
        out.alerts.append(
            {
                "alert_id": f"alert:{sc.case_id}:{n}",
                "case_id": sc.case_id,
                "name": alert.name,
                "service": alert.service,
                "metric": alert.metric,
                "fired_at": iso(sc.onset + timedelta(minutes=alert.offset)),
                "severity": alert.severity.value,
                "description": alert.description,
            }
        )

    out.cases.append(
        {
            "case_id": sc.case_id,
            "split": sc.split.value,
            "title": sc.title,
            "severity": sc.severity.value,
            "primary_service": sc.primary_service,
            "reported_symptom": sc.reported_symptom,
            "onset": iso(sc.onset),
            "window_start": iso(sc.window_start),
            "window_end": iso(sc.window_end),
        }
    )

    def resolve(selector: str) -> list[str]:
        kind, _, rest = selector.partition(":")
        if kind == "log" and rest.startswith("#"):
            ids = tag_to_ids.get(rest[1:])
            if not ids:
                raise ValueError(f"{sc.case_id}: label selector {selector} matched no log lines")
            return ids
        if kind == "dep" and rest.startswith("#"):
            if rest[1:] not in dep_tags:
                raise ValueError(f"{sc.case_id}: label selector {selector} matched no deployment")
            return [dep_tags[rest[1:]]]
        if kind in ("met", "gap"):
            return [f"{kind}:{sc.case_id}:{rest}"]
        return [selector]

    out.labels.append(
        GroundTruth(
            case_id=sc.case_id,
            root_cause=sc.label.root_cause,
            root_service=sc.label.root_service,
            mandatory_evidence=[[i for sel in group for i in resolve(sel)] for group in sc.label.mandatory],
            decoy_evidence=[i for sel in sc.label.decoys for i in resolve(sel)],
            acceptable_remediations=[RemediationType(r) for r in sc.label.remediations],
            rationale=sc.label.rationale,
        )
    )


def _render_burst(
    sc: Scenario, burst: LogBurst, rng: random.Random, sink: list[tuple[str, str, str, str, str]]
) -> None:
    span_seconds = max(60, (burst.end - burst.start) * 60)
    for i in range(burst.count):
        offset = int(span_seconds * i / max(1, burst.count)) + rng.randint(0, 20)
        ts = iso(sc.onset + timedelta(minutes=burst.start, seconds=offset))
        sink.append((ts, burst.service, burst.level, _fill(burst.template, burst.service, rng), burst.tag))


def generate(seed: int = DEFAULT_SEED) -> GeneratedDataset:
    out = GeneratedDataset()
    for index, sc in enumerate(SCENARIOS):
        _render_case(index, sc, seed, out)
    return out
