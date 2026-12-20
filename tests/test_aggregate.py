from __future__ import annotations

import math
from pathlib import Path

import pytest

from scripts.report.aggregate import (
    DEFAULT_WEIGHTS_PATH,
    aggregate_records,
    calculate_metric_score,
    evaluate_scores,
    geometric_mean,
    load_runs,
    load_scoring_config,
    weighted_geometric_mean,
)
from tests.sample_factory import (
    expected_sample_run_count,
    write_sample_raw_data,
)


@pytest.fixture()
def sample_runs(tmp_path: Path):
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root, inject_jitter=True)
    return load_runs(raw_root)


def test_load_and_aggregate_sample_data(sample_runs) -> None:
    assert len(sample_runs) == expected_sample_run_count()
    aggregates = aggregate_records(sample_runs, jitter_threshold=0.15)
    assert len(aggregates) == 18

    keyed = {
        (
            item["platform_group"],
            item["engine_id"],
            item["workload_id"],
        ): item
        for item in aggregates
    }
    s4 = keyed[("android", "hbox_mv", "S4")]
    assert s4["round_count"] == 2
    assert keyed[("pc", "wolf_original", "S1")]["round_count"] == 3


def test_range_over_15_percent_sets_jitter_warning(sample_runs) -> None:
    aggregates = aggregate_records(sample_runs, jitter_threshold=0.15)
    target = next(
        item
        for item in aggregates
        if item["platform_group"] == "pc"
        and item["engine_id"] == "imouto_life_monochrome"
        and item["workload_id"] == "S3a"
    )
    assert target["jitter_warning"] is True
    p99 = target["metrics"]["frame_pacing.p99_frame_ms"]
    assert p99["range_ratio"] == pytest.approx(0.31, abs=1e-12)
    assert "frame_pacing.p99_frame_ms" in {
        item["metric"] for item in target["jitter_metrics"]
    }


def test_stable_sample_has_no_jitter_warning(tmp_path: Path) -> None:
    raw_root = tmp_path / "stable_raw"
    write_sample_raw_data(raw_root, inject_jitter=False)
    aggregates = aggregate_records(
        load_runs(raw_root), jitter_threshold=0.15
    )
    assert not any(item["jitter_warning"] for item in aggregates)


def test_geometric_mean_matches_hand_calculation() -> None:
    expected = (100.0 * 400.0 * 100.0) ** (1.0 / 3.0)
    assert geometric_mean([100.0, 400.0, 100.0]) == pytest.approx(
        expected, rel=1e-12
    )

    expected_weighted = math.exp(
        0.25 * math.log(100.0) + 0.75 * math.log(400.0)
    )
    assert weighted_geometric_mean(
        {"load": 100.0, "smoothness": 400.0},
        {"load": 0.25, "smoothness": 0.75},
    ) == pytest.approx(expected_weighted, rel=1e-12)


def test_zero_floor_and_1000_score_cap() -> None:
    lower = calculate_metric_score(
        baseline_value=100.0,
        candidate_value=0.0,
        direction="lower",
        epsilon=1.0,
        score_cap=1000.0,
    )
    assert lower.raw_score == pytest.approx(10_000.0)
    assert lower.score == 1000.0
    assert lower.capped is True

    higher = calculate_metric_score(
        baseline_value=0.0,
        candidate_value=50.0,
        direction="higher",
        epsilon=1.0,
        score_cap=1000.0,
    )
    assert higher.raw_score == pytest.approx(5_000.0)
    assert higher.score == 1000.0
    assert higher.capped is True


def test_end_to_end_scores_are_computed_for_both_platforms(sample_runs) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = aggregate_records(
        sample_runs, jitter_threshold=float(config["jitter_threshold"])
    )
    scores = evaluate_scores(aggregates, config)
    by_group = {score["platform_group"]: score for score in scores}

    assert set(by_group) == {"pc", "android"}
    assert by_group["pc"]["baseline_engine_id"] == "wolf_original"
    assert by_group["android"]["baseline_engine_id"] == "hbox_mv"
    assert by_group["pc"]["overall_score"] > 100.0
    assert by_group["android"]["overall_score"] > 100.0
    assert set(by_group["pc"]["subscores"]) == {
        "load",
        "smoothness",
        "efficiency",
    }
    assert set(by_group["android"]["subscores"]) == {
        "load",
        "smoothness",
        "efficiency",
        "power_thermal",
    }
