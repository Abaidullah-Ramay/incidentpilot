"""Dataset reproducibility, split integrity, label resolution and label isolation."""

from __future__ import annotations

import inspect
import itertools
from datetime import timedelta

from incidentpilot.data.generator import DEFAULT_SEED, GeneratedDataset, generate
from incidentpilot.data.manifest import committed_manifest
from incidentpilot.data.scenarios import SCENARIOS
from incidentpilot.data.store import CaseRepository
from incidentpilot.domain.models import CaseBrief, RootCause, Split


def test_generation_is_deterministic(dataset: GeneratedDataset) -> None:
    assert generate(DEFAULT_SEED).content_hash() == dataset.content_hash()


def test_different_seed_changes_content(dataset: GeneratedDataset) -> None:
    assert generate(DEFAULT_SEED + 1).content_hash() != dataset.content_hash()


def test_hash_matches_committed_manifest(dataset: GeneratedDataset) -> None:
    manifest = committed_manifest()
    assert manifest is not None, "data/fixtures/dataset_manifest.json must be committed"
    assert manifest["content_sha256"] == dataset.content_hash()
    assert manifest["seed"] == DEFAULT_SEED


def test_split_sizes_and_label_coverage(dataset: GeneratedDataset) -> None:
    dev = [s for s in SCENARIOS if s.split is Split.DEV]
    holdout = [s for s in SCENARIOS if s.split is Split.HOLDOUT]
    assert (len(dev), len(holdout)) == (12, 6)
    assert {s.label.root_cause for s in dev} == set(RootCause)
    assert {s.label.root_cause for s in holdout} == set(RootCause)
    assert len({s.case_id for s in SCENARIOS}) == 18


def test_every_label_resolves_to_concrete_evidence(dataset: GeneratedDataset) -> None:
    log_ids = {row["log_id"] for row in dataset.logs}
    dep_ids = {row["deployment_id"] for row in dataset.deployments}
    for label in dataset.labels:
        assert label.mandatory_evidence, label.case_id
        for group in label.mandatory_evidence:
            assert group, f"{label.case_id}: empty evidence group"
            for item in group:
                if item.startswith("log:"):
                    assert item in log_ids
                elif item.startswith("dep:"):
                    assert item in dep_ids
                assert label.case_id in item or item.startswith(("rb:", "edge:"))


def test_case_windows_do_not_overlap() -> None:
    windows = sorted((s.window_start, s.window_end) for s in SCENARIOS)
    for (_, end), (start, _) in itertools.pairwise(windows):
        assert start - end > timedelta(hours=1)


def test_telemetry_gaps_are_really_missing(repo: CaseRepository) -> None:
    case = repo.get_case("INC-2411")
    assert case is not None
    points = repo.metric_points("INC-2411", "checkout-api", "db_pool_in_use", case.window_start, case.window_end)
    assert len(points) < 106 - 30


def test_ground_truth_is_not_reachable_from_the_case_repository() -> None:
    public = {name for name, _ in inspect.getmembers(CaseRepository, inspect.isfunction) if not name.startswith("_")}
    assert not any("label" in name or "truth" in name for name in public)
    assert not {"root_cause", "label", "mandatory_evidence"} & set(CaseBrief.model_fields)
