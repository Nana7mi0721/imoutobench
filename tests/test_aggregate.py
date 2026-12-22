from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from scripts.report.aggregate import (
    AggregateBundle,
    DEFAULT_WEIGHTS_PATH,
    RunRecord,
    aggregate_directory,
    aggregate_records,
    build_aggregate_payload,
    calculate_metric_score,
    evaluate_scores,
    geometric_mean,
    load_runs,
    load_scoring_config,
    scored_metrics_by_group_scenario,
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


def _runs_with_metric(
    metric_path: str, values: list[float]
) -> list[RunRecord]:
    section_name, metric_name = metric_path.split(".", 1)
    return [
        RunRecord(
            run_dir=Path(f"run_{index}"),
            meta={
                "run_id": f"unit_r{index}",
                "platform_group": "pc",
                "engine_id": "wolf_original",
                "workload_id": "S2",
            },
            summary={section_name: {metric_name: value}},
        )
        for index, value in enumerate(values, start=1)
    ]


def test_aggregate_discloses_presentmon_lost_etw_events_when_present() -> None:
    historical = aggregate_records(
        _runs_with_metric("frame_pacing.avg_fps", [60.0, 61.0])
    )[0]
    assert "presentmon_lost_etw_events" not in historical
    assert "presentmon_lost_etw_events_by_run" not in historical

    records = _runs_with_metric("frame_pacing.avg_fps", [60.0, 61.0])
    records[0].meta["presentmon_lost_etw_events"] = 0
    records[1].meta["presentmon_lost_etw_events"] = 3
    aggregate = aggregate_records(records)[0]

    assert aggregate["presentmon_lost_etw_events"] == 3
    assert aggregate["presentmon_lost_etw_events_by_run"] == {
        "unit_r1": 0,
        "unit_r2": 3,
    }


def test_observational_jank_does_not_trigger_jitter_gate() -> None:
    aggregates = aggregate_records(
        _runs_with_metric(
            "frame_pacing.jank_gt_33_33ms_pct", [0.0, 0.03, 0.0]
        ),
        jitter_threshold=0.15,
        scored_metrics_by_group_scenario={
            ("pc", "S2"): {"frame_pacing.p99_frame_ms"},
        },
        jitter_abs_deadbands={},
    )
    target = aggregates[0]

    assert target["jitter_warning"] is False
    assert target["jitter_metrics"] == []
    assert target["observational_jitter_metrics"] == [
        {
            "metric": "frame_pacing.jank_gt_33_33ms_pct",
            "range_ratio": None,
        }
    ]


def test_jitter_abs_deadband_suppresses_small_absolute_spread() -> None:
    in_deadband = aggregate_records(
        _runs_with_metric(
            "frame_pacing.avg_fps", [60.00, 60.02, 60.05]
        ),
        jitter_threshold=0.15,
        scored_metrics_by_group_scenario={
            ("pc", "S2"): {"frame_pacing.avg_fps"},
        },
        jitter_abs_deadbands={"frame_pacing.avg_fps": 0.5},
    )[0]
    assert in_deadband["jitter_warning"] is False
    assert in_deadband["jitter_metrics"] == []
    assert in_deadband["observational_jitter_metrics"] == []

    records = _runs_with_metric("latency_ms.save_load", [1.0, 1.0, 1.3])
    without_deadband = aggregate_records(records, jitter_threshold=0.15)[0]
    assert without_deadband["jitter_warning"] is True
    assert without_deadband["metrics"]["latency_ms.save_load"][
        "range_ratio"
    ] == pytest.approx(0.3)

    with_deadband = aggregate_records(
        records,
        jitter_threshold=0.15,
        jitter_abs_deadbands={"latency_ms.save_load": 10.0},
    )[0]
    assert with_deadband["jitter_warning"] is False


def test_scored_metric_past_deadband_and_threshold_still_warns(
    sample_runs,
) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = aggregate_records(
        sample_runs,
        jitter_threshold=float(config["jitter_threshold"]),
        scored_metrics_by_group_scenario=scored_metrics_by_group_scenario(
            config
        ),
        jitter_abs_deadbands=config["jitter_abs_deadbands"],
    )
    target = next(
        item
        for item in aggregates
        if item["platform_group"] == "pc"
        and item["engine_id"] == "imouto_life_monochrome"
        and item["workload_id"] == "S3a"
    )
    assert target["jitter_warning"] is True
    assert "frame_pacing.p99_frame_ms" in {
        item["metric"] for item in target["jitter_metrics"]
    }


def test_aggregate_directory_applies_config_jitter_gate(tmp_path: Path) -> None:
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root, inject_jitter=False)
    for round_index, value in enumerate([0.0, 0.03, 0.0], start=1):
        summary_path = (
            raw_root
            / (
                "sample_pc_imouto_life_monochrome_S2_"
                f"r{round_index}"
            )
            / "summary_metrics.json"
        )
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["frame_pacing"]["jank_gt_33_33ms_pct"] = value
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    bundle = aggregate_directory(raw_root, DEFAULT_WEIGHTS_PATH)
    target = next(
        item
        for item in bundle.aggregates
        if item["platform_group"] == "pc"
        and item["engine_id"] == "imouto_life_monochrome"
        and item["workload_id"] == "S2"
    )
    assert target["jitter_warning"] is False
    assert target["jitter_metrics"] == []
    assert [item["metric"] for item in target["observational_jitter_metrics"]] == [
        "frame_pacing.jank_gt_33_33ms_pct"
    ]


def test_v21_scoring_config_deadbands_and_pc_cpu_delta() -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)

    assert config["spec_version"] == "1.1"
    assert config["scoring_version"] == "2.1"
    deadbands = config["jitter_abs_deadbands"]
    assert deadbands["frame_pacing.avg_fps"] == pytest.approx(0.5)
    assert deadbands["frame_pacing.low_1pct_fps"] == pytest.approx(0.8)
    assert deadbands["latency_ms.cold_start_tti"] == pytest.approx(15.0)
    assert deadbands["resources.ram_or_pss_median_mb"] == pytest.approx(8.0)
    assert deadbands["resources.cpu_avg_pct"] == pytest.approx(0.15)
    assert deadbands["power_thermal.net_power_mw"] == pytest.approx(40.0)

    pc_metrics = {
        metric["id"]: metric
        for subscore in config["groups"]["pc"]["subscores"].values()
        for metric in subscore["metrics"]
    }
    cpu_metric = pc_metrics["s3b_cpu_avg_pct"]
    assert cpu_metric["delta"] == pytest.approx(0.5)
    assert cpu_metric["gamma"] == pytest.approx(0.7)

    scored = scored_metrics_by_group_scenario(config)
    assert "frame_pacing.avg_fps" in scored[("pc", "S3a")]
    assert "frame_pacing.p99_frame_ms" in scored[("pc", "S3a")]
    assert "resources.ram_or_pss_median_mb" not in scored[("pc", "S3a")]

    calibrated = calculate_metric_score(
        1.5,
        0.4,
        mode="damped_lower",
        delta=0.5,
        gamma=0.7,
    )
    noisy = calculate_metric_score(
        1.5,
        0.43,
        mode="damped_lower",
        delta=0.5,
        gamma=0.7,
    )
    assert calibrated.raw_score == pytest.approx(174.88, abs=0.02)
    assert noisy.raw_score == pytest.approx(170.92, abs=0.02)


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


def test_v2_scoring_modes_are_identity_at_equal_inputs() -> None:
    damped = calculate_metric_score(
        120.0,
        120.0,
        mode="damped_lower",
        delta=32.0,
        gamma=0.7,
    )
    ratio = calculate_metric_score(
        55.0,
        55.0,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )
    excess = calculate_metric_score(
        17.5,
        17.5,
        mode="excess_over_floor",
        delta=0.5,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )

    for result in (damped, ratio, excess):
        assert result.raw_score == pytest.approx(100.0, rel=1e-12)
        assert result.score == pytest.approx(100.0, rel=1e-12)
        assert result.capped is False
        assert result.clamped_low is False


def test_v2_scoring_modes_are_reciprocal_before_and_after_clamping() -> None:
    cases = [
        (
            {
                "baseline_value": 100.0,
                "candidate_value": 0.001,
                "mode": "damped_lower",
                "delta": 0.1,
                "gamma": 1.0,
            },
            {
                "baseline_value": 0.001,
                "candidate_value": 100.0,
                "mode": "damped_lower",
                "delta": 0.1,
                "gamma": 1.0,
            },
        ),
        (
            {
                "baseline_value": 55.0,
                "candidate_value": 50.0,
                "mode": "ratio_deficit",
                "delta": 0.02,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
            {
                "baseline_value": 50.0,
                "candidate_value": 55.0,
                "mode": "ratio_deficit",
                "delta": 0.02,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
        ),
        (
            {
                "baseline_value": 17.0,
                "candidate_value": 18.0,
                "mode": "excess_over_floor",
                "delta": 0.5,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
            {
                "baseline_value": 18.0,
                "candidate_value": 17.0,
                "mode": "excess_over_floor",
                "delta": 0.5,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
        ),
    ]

    for forward_args, reverse_args in cases:
        forward = calculate_metric_score(**forward_args)
        reverse = calculate_metric_score(**reverse_args)
        assert forward.score * reverse.score == pytest.approx(
            10_000.0, rel=1e-9
        )

    extreme_upper, extreme_lower = cases[0]
    upper = calculate_metric_score(**extreme_upper)
    lower = calculate_metric_score(**extreme_lower)
    assert upper.capped is True
    assert upper.clamped_low is False
    assert lower.capped is False
    assert lower.clamped_low is True


def test_ratio_deficit_rewards_progress_near_60_fps_ceiling() -> None:
    lower_improvement = calculate_metric_score(
        50.0,
        54.5,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )
    upper_improvement = calculate_metric_score(
        55.0,
        59.5,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )

    assert upper_improvement.raw_score > lower_improvement.raw_score * 1.3


def test_ratio_deficit_rejects_low_fps_stability_gaming() -> None:
    honest = calculate_metric_score(
        55.0,
        55.0,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )
    throttled = calculate_metric_score(
        55.0,
        29.0,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=30.0,
    )

    assert honest.score == pytest.approx(100.0)
    assert throttled.score < 50.0


def test_ratio_deficit_removes_average_fps_above_60_bonus() -> None:
    score = calculate_metric_score(
        56.38,
        55.58,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=62.34,
        candidate_pace=60.0,
    )

    assert score.effective_baseline == pytest.approx(56.38 / 62.34)
    assert score.effective_candidate == pytest.approx(55.58 / 60.0)
    assert score.effective_candidate > score.effective_baseline
    assert score.score == pytest.approx(112.27, abs=0.02)


def test_v2_metric_scores_clamp_to_symmetric_bounds() -> None:
    upper = calculate_metric_score(
        1000.0,
        0.0,
        mode="damped_lower",
        delta=0.1,
        gamma=1.0,
        score_floor=25.0,
        score_cap=400.0,
    )
    lower = calculate_metric_score(
        0.0,
        1000.0,
        mode="damped_lower",
        delta=0.1,
        gamma=1.0,
        score_floor=25.0,
        score_cap=400.0,
    )

    assert upper.score == 400.0
    assert upper.capped is True
    assert upper.clamped_low is False
    assert lower.score == 25.0
    assert lower.capped is False
    assert lower.clamped_low is True


def test_low_cpu_noise_floor_keeps_small_usage_gains_distinct() -> None:
    noise_floor = calculate_metric_score(
        1.5,
        0.43,
        mode="damped_lower",
        delta=0.25,
        gamma=0.7,
    )
    modest_gain = calculate_metric_score(
        1.5,
        0.8,
        mode="damped_lower",
        delta=0.25,
        gamma=0.7,
    )

    assert noise_floor.score - modest_gain.score > 40.0
    assert noise_floor.score > 190.0
    assert modest_gain.score > 140.0


def test_aggregate_payload_carries_collection_and_scoring_versions(
    sample_runs,
) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = aggregate_records(
        sample_runs, jitter_threshold=float(config["jitter_threshold"])
    )
    scores = evaluate_scores(aggregates, config)
    payload = build_aggregate_payload(
        AggregateBundle(runs=tuple(sample_runs), aggregates=tuple(aggregates)),
        scores,
        DEFAULT_WEIGHTS_PATH,
        scoring_version=str(config["scoring_version"]),
    )

    assert payload["spec_version"] == "1.1"
    assert payload["scoring_version"] == "2.1"
    assert all(score["score_floor"] == 25.0 for score in payload["scores"])
    assert all(score["score_cap"] == 400.0 for score in payload["scores"])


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
    assert by_group["pc"]["scoring_version"] == "2.1"
    assert by_group["android"]["scoring_version"] == "2.1"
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


def test_lwsmf_scoring_config_compares_candidate_to_steam_original() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "configs"
        / "scoring_weights_lwsmf.json"
    )
    config = load_scoring_config(path)

    assert config["spec_version"] == "1.1"
    assert config["scoring_version"] == "2.1"
    assert config["candidate_engine_id"] == "lwsmf"
    assert config["baseline_engines"] == {
        "pc": "lwsmf_steam_original",
    }
    assert set(config["groups"]) == {"pc"}
    assert set(config["groups"]["pc"]["subscores"]) == {
        "load",
        "smoothness",
        "efficiency",
    }
