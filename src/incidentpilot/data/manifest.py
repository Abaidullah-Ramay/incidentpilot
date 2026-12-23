"""Committed dataset provenance: ``data/fixtures/dataset_manifest.json`` and ``data/fixtures/labels.json``.

The SQLite file is a git-ignored build artefact; the manifest pins what it must contain (version, seed, split, row
counts, SHA-256 content hash). ``incidentpilot seed`` regenerates and compares; readiness fails on mismatch so a
stale or hand-edited dataset is never evaluated silently.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from incidentpilot.config import PROJECT_ROOT
from incidentpilot.data.generator import DATASET_VERSION, GeneratedDataset
from incidentpilot.data.scenarios import REFERENCE_DATE, SCENARIOS

MANIFEST_PATH = PROJECT_ROOT / "data" / "fixtures" / "dataset_manifest.json"
LABELS_PATH = PROJECT_ROOT / "data" / "fixtures" / "labels.json"


def build_manifest(ds: GeneratedDataset, seed: int) -> dict[str, Any]:
    return {
        "name": "halyard-incidents",
        "version": DATASET_VERSION,
        "seed": seed,
        "reference_date": REFERENCE_DATE.isoformat(),
        "content_sha256": ds.content_hash(),
        "fictional": True,
        "generator": "incidentpilot.data.generator (python -m incidentpilot seed)",
        "counts": {
            "cases": len(ds.cases),
            "logs": len(ds.logs),
            "metric_points": len(ds.metric_points),
            "deployments": len(ds.deployments),
            "alerts": len(ds.alerts),
        },
        "split": {split: [s.case_id for s in SCENARIOS if s.split.value == split] for split in ("dev", "holdout")},
        "label_distribution": {
            split: _distribution(
                [
                    lbl.root_cause.value
                    for lbl in ds.labels
                    if next(s for s in SCENARIOS if s.case_id == lbl.case_id).split.value == split
                ]
            )
            for split in ("dev", "holdout")
        },
    }


def _distribution(values: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))


def write_manifest(ds: GeneratedDataset, seed: int) -> None:
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(build_manifest(ds, seed), indent=2) + "\n")
    LABELS_PATH.write_text(json.dumps([lbl.model_dump(mode="json") for lbl in ds.labels], indent=1) + "\n")


def committed_manifest() -> dict[str, Any] | None:
    if not MANIFEST_PATH.exists():
        return None
    return json.loads(MANIFEST_PATH.read_text())  # type: ignore[no-any-return]


def manifest_status(dataset_path: Path) -> dict[str, Any]:
    manifest = committed_manifest()
    expected = manifest["content_sha256"] if manifest else None
    if not dataset_path.exists():
        return {"ok": False, "seeded": False, "message": "dataset not seeded; run `uv run incidentpilot seed`"}
    conn = sqlite3.connect(f"file:{dataset_path}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'content_hash'").fetchone()
    finally:
        conn.close()
    actual = row[0] if row else None
    ok = expected is not None and actual == expected
    return {
        "ok": ok,
        "seeded": True,
        "content_sha256": actual,
        "expected_sha256": expected,
        "message": "dataset matches committed manifest" if ok else "dataset hash differs from manifest; reseed",
    }
